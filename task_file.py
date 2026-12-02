# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Resolve the task of a planner or worker run from the inputs of its dispatch.

The controller commits each task as the ``task`` evidence file
``.state/evidence/task-<hex>.json`` (``task_build``) and launches one planner
or worker run per task with a plain ``workflow_dispatch`` whose inputs name
the contribution, the task id, the revision and the evidence id of that task
file. Every reader of the task of a run (the trusted pre-agent steps of the
worker and the planner, and the trusted jobs after them) resolves it with
``resolve``: the file is read at the commit the run runs (``GITHUB_SHA``),
checked against every input, and the references it names without a commit
are filled with that commit (and the plan ``url``).

Standard library only: the pre-agent steps run it with the runner's
``python3`` and ``gh``.

    python3 task_file.py resolve --out TASK.json

reads the inputs from the environment (``CONTRIBUTION_ID``, ``TASK_ID``,
``REVISION``, ``TASK_FILE`` and ``GITHUB_SHA``), prints the evidence id of the
task file and exits 0; exits 1 when an input or the file is refused, and 3
when the file cannot be read.

    python3 task_file.py history-files --task TASK.json --history HISTORY.json --out DIR

fetches the evidence files the verified history of the task lists
(``data.files``: every plan and every worker report of the contribution, and
its newest CI logs), from the checkout of the control repository when the
file is there with the digest the history names, else at the commit of the
history reference, checks each
against its SHA-256, its id, its kind and the contribution, and writes it to
``DIR/<evidence_id>.json`` with an ``index.json`` that lists them. Same exit
codes.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable

CONTROL_REPO = "riseproject-dev/porting-agent"
KIND = "task"
# The bytes of a task file, at most (the bound of a state record).
MAX_FILE_BYTES = 262144
_COMMIT = re.compile(r"^[0-9a-f]{40}$")
_DIGEST = re.compile(r"^[0-9a-f]{64}$")
_TASK_ID = re.compile(r"^task-[0-9a-f]{32}$")
_EVIDENCE_PATH = re.compile(r"^\.state/evidence/[A-Za-z0-9._-]+\.json$")
# What a resolved task adds to the file, and what a task file never holds.
RESOLVED_FIELDS = ("task_file",)
_CONTRIBUTION = re.compile(r"^[A-Za-z0-9_.-]+/[1-9][0-9]{0,9}$")
_EVIDENCE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
# The kinds of evidence a history delivers as files, and how many files and
# bytes one run fetches at most.
HISTORY_FILE_KINDS = ("plan", "worker_report", "ci_log")
MAX_HISTORY_FILES = 2000
MAX_HISTORY_FILES_BYTES = 64 * 1024 * 1024


class Refused(ValueError):
    """An input, or the file it names, is not the task of this run."""


class Unavailable(OSError):
    """The file could not be read from the control repository."""


def evidence_id(dedupe_key: str) -> str:
    """The id of the task file of the task ``dedupe_key``."""
    return "task-" + hashlib.sha256(dedupe_key.encode()).hexdigest()[:32]


def path_of(eid: str) -> str:
    return f".state/evidence/{eid}.json"


def reference(dedupe_key: str, ref: str, sha256: str) -> dict:
    """The reference to the task file of ``dedupe_key`` at the commit
    ``ref`` that a resolved task carries (``task_file``)."""
    eid = evidence_id(dedupe_key)
    return {"repository": CONTROL_REPO, "ref": ref, "path": path_of(eid), "sha256": sha256,
            "evidence_id": eid}


def gh_fetch(repository: str, ref: str, path: str) -> bytes:
    """The bytes of ``path`` of ``repository`` at the commit ``ref``, read
    with the job's token (``GH_TOKEN``): with ``gh`` where the runner has it,
    else with the same API request of the standard library."""
    url = f"https://api.github.com/repos/{repository}/contents/{path}?ref={ref}"
    try:
        if shutil.which("gh"):
            done = subprocess.run(
                ["gh", "api", "-H", "Accept: application/vnd.github.raw+json",
                 f"/repos/{repository}/contents/{path}?ref={ref}"],
                capture_output=True, check=True, timeout=120)
            return done.stdout
        headers = {"Accept": "application/vnd.github.raw+json",
                   "X-GitHub-Api-Version": "2022-11-28"}
        token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
        if token:
            headers["Authorization"] = f"Bearer {token}"
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers),
                                    timeout=120) as response:
            return response.read(MAX_FILE_BYTES + 1)
    except (OSError, subprocess.SubprocessError, urllib.error.URLError) as error:
        raise Unavailable(f"{path} could not be read: {error}") from error


def _fill(item: object, ref: str, *, url: bool) -> None:
    """Name the commit in a reference of the task file (and the URL of a
    plan), after checking its shape."""
    if item is None:
        return
    if not isinstance(item, dict) or not isinstance(item.get("path"), str) \
            or not _EVIDENCE_PATH.fullmatch(item["path"]) \
            or not isinstance(item.get("sha256"), str) or not _DIGEST.fullmatch(item["sha256"]) \
            or {"repository", "ref", "url"} & set(item):
        raise Refused("a reference of the task file is malformed")
    item["repository"], item["ref"] = CONTROL_REPO, ref
    if url:
        item["url"] = f"https://raw.githubusercontent.com/{CONTROL_REPO}/{ref}/{item['path']}"


def inputs_from(environ: dict) -> dict:
    """The dispatch inputs of a run as ``resolve`` takes them, from the
    environment the workflow sets from them: never interpolated into a
    script, so an input is only ever data."""
    return {"contribution_id": environ.get("CONTRIBUTION_ID"), "task_id": environ.get("TASK_ID"),
            "revision": environ.get("REVISION"), "task_file": environ.get("TASK_FILE"),
            "ref": environ.get("GITHUB_SHA")}


def check_inputs(inputs: object) -> dict:
    """The dispatch inputs, checked: ``{"contribution_id", "task_id",
    "revision" (an int), "task_file", "ref"}``. Raises ``Refused``."""
    if not isinstance(inputs, dict):
        raise Refused("the dispatch inputs are not an object")
    cid, key, eid, ref = (inputs.get(name) for name in ("contribution_id", "task_id",
                                                        "task_file", "ref"))
    revision = inputs.get("revision")
    if not isinstance(cid, str) or not _CONTRIBUTION.fullmatch(cid):
        raise Refused("bad contribution id")
    if not isinstance(key, str) or not key.startswith(cid + "@") or len(key) > 256:
        raise Refused("bad task id")
    if isinstance(revision, str) and re.fullmatch(r"0|[1-9][0-9]{0,9}", revision):
        revision = int(revision)
    if not isinstance(revision, int) or isinstance(revision, bool) or revision < 0:
        raise Refused("bad revision")
    if not isinstance(eid, str) or not _TASK_ID.fullmatch(eid):
        raise Refused("bad task file evidence id")
    if eid != evidence_id(key):
        raise Refused("the task file id is not derived from the task id")
    if not isinstance(ref, str) or not _COMMIT.fullmatch(ref):
        raise Refused("bad control commit")
    return {"contribution_id": cid, "task_id": key, "revision": revision, "task_file": eid,
            "ref": ref}


def resolve(inputs: object, fetch: Callable[[str, str, str], bytes] | None = None,
            validate: Callable[[dict], None] | None = None) -> dict:
    """The task of the run whose dispatch ``inputs`` are given
    (``check_inputs``): the task file they name, read with ``fetch(repository,
    ref, path)`` at the commit the run runs, and checked against every
    input. Raises ``Refused`` when an input or the file is not the task of
    the run, and lets ``Unavailable`` of the fetch through (``gh_fetch``
    unless ``fetch`` is given). ``validate`` (the trusted jobs that have the
    schemas pass ``schemas.validate("task", ...)``) checks the resolved task,
    and a ``ValueError`` it raises is a refusal; the pre-agent steps, which
    have only the standard library, check the fields they use."""
    fetch = fetch or gh_fetch
    given = check_inputs(inputs)
    path = path_of(given["task_file"])
    raw = fetch(CONTROL_REPO, given["ref"], path)
    if len(raw) > MAX_FILE_BYTES:
        raise Refused("the task file is over its bound")
    try:
        document = json.loads(raw)
    except ValueError as error:
        raise Refused("the task file is not JSON") from error
    if not isinstance(document, dict) or document.get("kind") != KIND \
            or document.get("evidence_id") != given["task_file"]:
        raise Refused("task file identity mismatch")
    data = document.get("data")
    if not isinstance(data, dict) or set(data) & set(RESOLVED_FIELDS):
        raise Refused("the task file holds no task, or holds the fields of a resolved task")
    for name, value in (("contribution_id", given["contribution_id"]),
                        ("dedupe_key", given["task_id"]), ("revision", given["revision"])):
        if data.get(name) != value:
            raise Refused(f"the task file and the dispatch inputs differ in {name}")
    ref = dict(reference(given["task_id"], given["ref"], hashlib.sha256(raw).hexdigest()))
    resolved = dict(data)
    context = resolved["context"] = dict(resolved.get("context") or {})
    for name in ("history", "report"):
        if context.get(name) is not None:
            context[name] = dict(context[name])
            _fill(context[name], ref["ref"], url=False)
    items = []
    for item in context.get("reason_evidence") or []:
        item = dict(item)
        if item.get("reference") is not None:
            item["reference"] = dict(item["reference"])
            _fill(item["reference"], ref["ref"], url=True)
        items.append(item)
    if "reason_evidence" in context:
        context["reason_evidence"] = items
    resolved["task_file"] = ref
    if validate is not None:
        try:
            validate(resolved)
        except ValueError as error:
            raise Refused(f"the resolved task is invalid: {str(error)[:300]}") from error
    return resolved


def _local(root: Path | None, path: str, sha256: str) -> bytes | None:
    """The bytes of ``path`` in the checkout ``root`` when it is a regular
    file there with the digest ``sha256``, else ``None``: a file with the
    digest the verified history names is that file, whatever commit the
    checkout is at, and reading it there costs no API request."""
    if root is None:
        return None
    file = root / path
    try:
        if file.is_symlink() or not file.is_file() or file.stat().st_size > MAX_FILE_BYTES:
            return None
        raw = file.read_bytes()
    except OSError:
        return None
    return raw if hashlib.sha256(raw).hexdigest() == sha256 else None


def history_files(task: object, history: object, out: Path,
                  fetch: Callable[[str, str, str], bytes] | None = None,
                  checkout: Path | None = None) -> list[dict]:
    """Fetch the files the history of the resolved ``task`` lists
    (``history["data"]["files"]``) into ``out``, each checked against its
    SHA-256, its evidence id, its kind and the contribution of the task, and
    return the index written to ``out/index.json``: ``{"evidence_id",
    "kind", "file", "bytes"}`` per file, in the order of the history (oldest
    first). A file is read from ``checkout`` (the checkout of the control
    repository the run works in) when it is there with the digest the
    history names, else at the commit of the history reference of the
    task. Raises ``Refused`` for a list or a file that is not what the
    history names, and lets ``Unavailable`` of the fetch through."""
    fetch = fetch or gh_fetch
    if not isinstance(task, dict) or not isinstance(history, dict):
        raise Refused("the task or the history is not an object")
    reference_ = (task.get("context") or {}).get("history")
    if not isinstance(reference_, dict) or reference_.get("repository") != CONTROL_REPO \
            or not isinstance(reference_.get("ref"), str) \
            or not _COMMIT.fullmatch(reference_["ref"]):
        raise Refused("the task names no resolved history")
    data = history.get("data")
    if history.get("kind") != "work_history" \
            or history.get("evidence_id") != reference_.get("evidence_id") \
            or not isinstance(data, dict):
        raise Refused("the history is not the history of the task")
    listed = data.get("files") or []
    if not isinstance(listed, list) or len(listed) > MAX_HISTORY_FILES:
        raise Refused("the list of history files is malformed or over its bound")
    out.mkdir(parents=True, exist_ok=True)
    index, total, seen = [], 0, set()
    for item in listed:
        if not isinstance(item, dict) or not isinstance(item.get("evidence_id"), str) \
                or not _EVIDENCE_ID.fullmatch(item["evidence_id"]) \
                or item["evidence_id"] in seen \
                or item.get("kind") not in HISTORY_FILE_KINDS \
                or not isinstance(item.get("sha256"), str) \
                or not _DIGEST.fullmatch(item["sha256"]):
            raise Refused("an entry of the history files is malformed")
        eid = item["evidence_id"]
        seen.add(eid)
        raw = _local(checkout, path_of(eid), item["sha256"])
        if raw is None:
            raw = fetch(CONTROL_REPO, reference_["ref"], path_of(eid))
        total += len(raw)
        if len(raw) > MAX_FILE_BYTES or total > MAX_HISTORY_FILES_BYTES:
            raise Refused(f"the history file {eid} is over its bound")
        if hashlib.sha256(raw).hexdigest() != item["sha256"]:
            raise Refused(f"the history file {eid} does not match its digest")
        try:
            document = json.loads(raw)
        except ValueError as error:
            raise Refused(f"the history file {eid} is not JSON") from error
        if not isinstance(document, dict) or document.get("evidence_id") != eid \
                or document.get("kind") != item["kind"] \
                or document.get("contribution_id") != task.get("contribution_id"):
            raise Refused(f"the history file {eid} is not the evidence the history names")
        (out / f"{eid}.json").write_bytes(raw)
        index.append({"evidence_id": eid, "kind": item["kind"], "file": f"{eid}.json",
                      "bytes": len(raw)})
    (out / "index.json").write_text(json.dumps(index, indent=2))
    return index


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="task_file.py")
    sub = parser.add_subparsers(dest="command", required=True)
    one = sub.add_parser("resolve", help="resolve the task of this run from its dispatch "
                                         "inputs in the environment")
    one.add_argument("--out", required=True, type=Path)
    two = sub.add_parser("history-files", help="fetch and verify the evidence files the "
                                               "history of the task lists")
    two.add_argument("--task", required=True, type=Path)
    two.add_argument("--history", required=True, type=Path)
    two.add_argument("--out", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "history-files":
            index = history_files(json.loads(args.task.read_text()),
                                  json.loads(args.history.read_text()), args.out,
                                  checkout=Path.cwd())
            print(f"verified {len(index)} history files in {args.out}")
            return 0
        resolved = resolve(inputs_from(dict(os.environ)))
    except Refused as error:
        print(f"task file refused: {error}", file=sys.stderr)
        return 1
    except Unavailable as error:
        print(str(error), file=sys.stderr)
        return 3
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(resolved, indent=2))
    print(f"resolved task {resolved['task_file']['evidence_id']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
