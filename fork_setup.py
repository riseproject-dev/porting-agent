# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The controller's provisioning pass, as the steps of the controller workflow.

Before the controller reconciles, it creates the fork and the development
branch of one request in `queued.provisioning`, itself and synchronously:

- ``select`` picks the request from the committed state and reads the
  upstream and the repository at the fork's name;
- ``create`` creates the fork with the creation-only App token and polls
  until it answers;
- ``initialize`` sets the fork up and creates the development branch with the
  App token restricted to that one fork.

Each step writes the outcome of the pass when it ends it (`provisioning`):
``provisioned``, ``failed`` (a definite failure with its closed code) or
``temporary``. An App token that is missing is a temporary failure: no step
ever uses another token in its place. A step never fails the workflow: the
controller folds the outcome into the lifecycle in the same run, after its
own read of the fork and the branch.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

import collect
import provisioning
import state
from common import CONTROL_REPO

PLAN = "plan.json"
OUTCOME = "outcome.json"


def _write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2))


def _outputs(**values) -> None:
    output = os.environ.get("GITHUB_OUTPUT")
    lines = "".join(f"{k}={str(v).lower() if isinstance(v, bool) else v}\n"
                    for k, v in values.items())
    if output:
        with open(output, "a") as f:
            f.write(lines)
    print(lines, end="")


def _end(directory: Path, plan: dict, error: BaseException) -> None:
    """End the pass on an error: write its outcome, unless nothing was
    attempted."""
    out = provisioning.failure_outcome(plan, error)
    if out is not None:
        _write(directory / OUTCOME, out)
    print(json.dumps({"contribution": plan.get("contribution_id"),
                      "status": out["status"] if out else "refused",
                      "failure": out["failure"] if out else None}))


def select(root: Path, directory: Path, reader=None) -> bool:
    """Pick the request of this pass and read what its fork needs. Returns
    whether the pass goes on."""
    policy = json.loads((root / "policy.json").read_text())
    records = state.StateStore(root, policy).load_all("contributions").values()
    record = provisioning.select(records, policy)
    if record is None:
        _outputs(proceed=False, create=False)
        return False
    base = {"contribution_id": record["contribution_id"], "revision": record["revision"],
            "base_sha": record["upstream"]["base_sha"]}
    try:
        plan = provisioning.preflight(reader or collect.Api(cache=False), record, policy)
    except Exception as error:  # every failure is an outcome
        _end(directory, base, error)
        _outputs(proceed=False, create=False)
        return False
    _write(directory / PLAN, plan)
    _outputs(proceed=True, create=plan["create"], fork_name=plan["fork_name"])
    return True


def _token(directory: Path, plan: dict, name: str) -> str | None:
    """The App token of a step, or ``None`` after the outcome of a missing
    one: a temporary failure, never another token in its place."""
    token = os.environ.get(name)
    if not token:
        _write(directory / OUTCOME, provisioning.outcome(plan, "temporary", failure="token"))
        print(json.dumps({"contribution": plan["contribution_id"], "status": "temporary",
                          "failure": "token", "token": name}))
    return token or None


def create(directory: Path, reader=None, creator=None) -> bool:
    plan = json.loads((directory / PLAN).read_text())
    try:
        if creator is None:
            token = _token(directory, plan, "UPSTREAMING_CREATION_TOKEN")
            if token is None:
                _outputs(proceed=False)
                return False
            creator = provisioning.WriteApi(token=token)
        plan = provisioning.create_or_reuse(reader or collect.Api(cache=False), creator, plan)
    except Exception as error:  # every failure is an outcome
        _end(directory, plan, error)
        _outputs(proceed=False)
        return False
    _write(directory / PLAN, plan)
    _outputs(proceed=True)
    return True


def initialize(directory: Path, api=None) -> bool:
    plan = json.loads((directory / PLAN).read_text())
    try:
        if api is None:
            token = _token(directory, plan, "UPSTREAMING_FORK_TOKEN")
            if token is None:
                return False
            api = provisioning.WriteApi(token=token)
        done = provisioning.initialize(api, plan)
    except Exception as error:  # every failure is an outcome
        _end(directory, plan, error)
        return False
    _write(directory / OUTCOME, provisioning.outcome(done, "provisioned"))
    print(json.dumps({"contribution": plan["contribution_id"], "status": "provisioned",
                      "fork": plan["fork"], "enabled_workflows": done["enabled_workflows"],
                      "disabled_workflows": done["disabled_workflows"]}))
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=provisioning.STAGES)
    parser.add_argument("--root", type=Path, default=Path("."))
    parser.add_argument("--dir", type=Path, required=True,
                        help="where the plan and the outcome of the pass are written")
    args = parser.parse_args(argv)
    if os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("GITHUB_REPOSITORY") != CONTROL_REPO \
            or os.environ.get("GITHUB_REF") != "refs/heads/main":
        raise provisioning.ProvisionError(
            "fork mutations are allowed only in trusted control-repository workflows on main")
    if args.mode == "select":
        select(args.root, args.dir)
    elif args.mode == "create":
        create(args.dir)
    else:
        initialize(args.dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
