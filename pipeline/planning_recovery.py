# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Recover a trusted planning publication interrupted after Result resolution."""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

from pipeline.common import canonical_json
from scripts.plan_gate import validate
from scripts.run_result import PROPOSAL_ARTIFACT

MAX_FILE_BYTES = 512 * 1024


class PlanningRecoveryError(ValueError):
    pass


def _load(directory: Path, name: str) -> dict:
    path = directory / name
    if path.is_symlink() or not path.is_file():
        raise PlanningRecoveryError(f"{name}: expected one regular file")
    if path.stat().st_size > MAX_FILE_BYTES:
        raise PlanningRecoveryError(f"{name}: oversized")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise PlanningRecoveryError(f"{name}: invalid JSON") from error
    if not isinstance(value, dict):
        raise PlanningRecoveryError(f"{name}: expected object")
    return value


def recover(directory: Path, run_id: str) -> dict:
    if not re.fullmatch(r"[1-9][0-9]{0,19}", str(run_id)):
        raise PlanningRecoveryError("invalid planner run ID")
    task = _load(directory, "task.json")
    result = _load(directory, "result.json")
    proposal = _load(directory, "proposal.json")
    plan = _load(directory, "plan.json")
    if task.get("task") != "planning":
        raise PlanningRecoveryError("recovery accepts only planning tasks")
    if str(result.get("run_id")) != str(run_id) or result.get("run_attempt") != 1:
        raise PlanningRecoveryError("verified Result does not match planner run attempt")
    for key in ("artifact_id", "name", "digest"):
        if not result.get(key):
            raise PlanningRecoveryError(f"verified Result missing {key}")
    if not isinstance(result["artifact_id"], int) or isinstance(result["artifact_id"], bool):
        raise PlanningRecoveryError("verified Result artifact ID is malformed")
    if result["name"] != PROPOSAL_ARTIFACT:
        raise PlanningRecoveryError("verified Result artifact has the wrong name")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", str(result["digest"])):
        raise PlanningRecoveryError("verified Result artifact digest is malformed")
    validate(plan, proposal, task)
    outcome = {
        "status": "planning",
        "failure_class": None,
        "reason": None,
        "stage": "result",
    }
    (directory / "outcome.json").write_text(canonical_json(outcome), encoding="utf-8")
    (directory / "recovered-planning").write_text(
        f"run_id={run_id}\nartifact_id={result['artifact_id']}\n",
        encoding="utf-8",
    )
    return outcome


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m planning_recovery")
    parser.add_argument("--directory", required=True, type=Path)
    parser.add_argument("--run-id", required=True)
    args = parser.parse_args(argv)
    try:
        outcome = recover(args.directory, args.run_id)
    except PlanningRecoveryError as error:
        print(f"::error::{error}")
        return 1
    print(json.dumps(outcome))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
