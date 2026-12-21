# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Resolve the Result of a planner or worker run: the proposal artifact that
its own ``safe_outputs`` job uploaded (plan 15.3).

The trusted job after the agent (the worker's ``publish``, the planner's
``record``) runs only once ``safe_outputs`` succeeded and reported exactly one
upload. It reads the artifacts of its own run through the Actions API and
requires exactly one unexpired artifact named ``porting-out``
(``tasks.PROPOSAL_ARTIFACT``: the name the native handler gives the uploaded
directory) whose run is this run, at attempt 1. That artifact's ID, name and
digest are the only artifact the job may download, and its bytes must match
the digest. Its content is the agent's and stays untrusted: every check of a
gate reads it.

The task of the run is resolved from its dispatch inputs (``task_file``),
at the commit the run runs, and written as ``task.json``.

    python -m scripts.run_result --run-id N --repo OWNER/REPO --out DIR [--inputs FILE]

The inputs are read from the environment of the run itself, or, for the
publish-only retry of an earlier run, from ``--inputs`` (the ``inputs.json``
its publication artifact kept), whose commit must be the commit that run ran
(read back from the API). Exit 0 with ``proposal.zip``, ``result.json`` and ``task.json`` in ``DIR``;
exit 1 (with ``outcome.json``, ``rejected``) when there is no usable Result;
exit 3 (``infra_error``) when GitHub could not be read.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

from pipeline import schemas
from scripts import task_file

PROPOSAL_ARTIFACT = "porting-out"
_RUN_ID = re.compile(r"^[1-9][0-9]{0,19}$")


class ResultError(ValueError):
    """No usable Result: the trusted job must not publish."""


@dataclass(frozen=True)
class ProposalArtifact:
    artifact_id: int
    name: str
    digest: str            # "sha256:<hex>" as reported by the artifact API
    run_id: str
    run_attempt: int


def select(artifacts: list[dict], *, run_id: str, run_attempt: int) -> ProposalArtifact:
    """The proposal artifact of the run ``run_id`` among ``artifacts`` (the
    ``artifacts`` of GET /repos/{repo}/actions/runs/{run_id}/artifacts)."""
    if not _RUN_ID.fullmatch(str(run_id)):
        raise ResultError("invalid run id")
    if run_attempt != 1:
        raise ResultError(f"the Result of run attempt {run_attempt} is not used, only attempt 1")
    found = [a for a in artifacts if isinstance(a, dict) and a.get("name") == PROPOSAL_ARTIFACT
             and not a.get("expired")]
    if len(found) != 1:
        raise ResultError(f"expected exactly one unexpired {PROPOSAL_ARTIFACT} artifact, "
                          f"found {len(found)}")
    art = found[0]
    if str((art.get("workflow_run") or {}).get("id")) != str(run_id):
        raise ResultError("the artifact belongs to another run")
    digest = art.get("digest") or ""
    if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise ResultError("artifact digest missing")
    try:
        aid = int(art["id"])
    except (KeyError, TypeError, ValueError):
        raise ResultError("artifact ID missing") from None
    return ProposalArtifact(artifact_id=aid, name=PROPOSAL_ARTIFACT, digest=digest,
                            run_id=str(run_id), run_attempt=run_attempt)


def check_bytes(data: bytes, art: ProposalArtifact) -> None:
    if "sha256:" + hashlib.sha256(data).hexdigest() != art.digest:
        raise ResultError("downloaded artifact does not match its digest")


def _write_status(out: Path, status: str, failure_class: str, reason: str) -> None:
    out.mkdir(parents=True, exist_ok=True)
    (out / "outcome.json").write_text(json.dumps(
        {"status": status, "failure_class": failure_class, "reason": reason[:2000],
         "stage": "result"}, indent=2))


def main(argv: list[str] | None = None) -> int:
    from pipeline.collect import Api, CollectError

    parser = argparse.ArgumentParser(prog="python -m scripts.run_result")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--inputs", type=Path,
                        help="the dispatch inputs of an earlier run (a publish-only retry)")
    args = parser.parse_args(argv)
    try:
        api = Api()
        if args.inputs:
            # An earlier run: its attempt and its commit are read back.
            inputs = json.loads(args.inputs.read_text())
            if not _RUN_ID.fullmatch(str(args.run_id)):
                raise ResultError("invalid run id")
            run = api.get(f"/repos/{args.repo}/actions/runs/{args.run_id}")
            if not isinstance(inputs, dict) or inputs.get("ref") != (run or {}).get("head_sha"):
                raise ResultError("the kept inputs do not name the commit the run ran")
            attempt = int((run or {}).get("run_attempt") or 0)
        else:
            inputs = task_file.inputs_from(dict(os.environ))
            attempt = int(os.environ.get("GITHUB_RUN_ATTEMPT") or 1)
        # The task of the run, from its dispatch inputs, read at the commit
        # the run runs and checked against every input.
        task = task_file.resolve(inputs, validate=lambda t: schemas.validate("task", t))
        artifacts = api.paginate(
            f"/repos/{args.repo}/actions/runs/{args.run_id}/artifacts?per_page=100",
            key="artifacts", max_pages=2)
        art = select(artifacts, run_id=args.run_id, run_attempt=attempt)
        data = api.get_bytes(f"/repos/{args.repo}/actions/artifacts/{art.artifact_id}/zip")
        check_bytes(data, art)
    except (ResultError, task_file.Refused) as error:
        print(f"no publish: {error}", file=sys.stderr)
        _write_status(args.out, "rejected", "validation", str(error))
        return 1
    except (CollectError, json.JSONDecodeError, OSError, ValueError) as error:
        # (``task_file.Unavailable`` is an OSError.) GitHub could not be
        # read: nothing is published, and the controller decides the run.
        print(f"no publish (infrastructure): {error}", file=sys.stderr)
        _write_status(args.out, "infra_error", "infrastructure", str(error))
        return 3
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "proposal.zip").write_bytes(data)
    (args.out / "result.json").write_text(json.dumps(asdict(art), indent=2))
    (args.out / "task.json").write_text(json.dumps(task, indent=2))
    # The inputs, kept in the publication artifact for a publish-only retry.
    (args.out / "inputs.json").write_text(json.dumps(task_file.check_inputs(inputs), indent=2))
    print(json.dumps(asdict(art)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
