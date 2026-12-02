# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The fork a trusted writer workflow serializes on.

``handoff.yml`` and ``dev-pr.yml`` write one contribution fork. (The push
job of a worker run pushes with a lease on the head its task started from,
so it needs no serialization: a write of another writer in between makes its
push fail, never overwrite. The controller sets the fork up before the first
task of a request, creates the development branch of a new request only,
and never moves a branch.) Their concurrency group is
``porting-fork-writer-<fork>`` with ``queue: max``, so the writers of one
fork run one after another, in the order they were launched, and those of
other forks run in parallel. The group is built from the ``fork`` input,
which the controller fills; this module is the single rule for the value, and
each workflow checks, before any write, that its input is the fork the
committed state names for its operation, so a wrong input only costs the run.

The fork is the one the contribution record names; before provisioning has
recorded one it is the repository the operation targets. A record that has no
fork (a planning task) uses ``NONE``.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

from common import contribution_file_id

NONE = "-"
_FORK = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_OPERATION = re.compile(r"^op-[0-9a-f]{24}$")


class ForkMismatch(ValueError):
    """The ``fork`` input is not the fork of the operation or record."""


def fork_of(record: dict, operation: dict | None = None) -> str:
    """The fork whose writers are serialized together."""
    named = (record.get("fork") or {}).get("name")
    if not named and operation is not None:
        named = (operation.get("target") or {}).get("repository")
    return named or NONE


def check(value: str, expected: str) -> None:
    if value != expected or (value != NONE and (
            not _FORK.fullmatch(value) or {".", ".."} & set(value.split("/")))):
        raise ForkMismatch(f"the fork input {value!r} is not the fork of the operation, {expected!r}")


def _read(root: Path, kind: str, name: str) -> dict:
    return json.loads((root / ".state" / kind / f"{name}.json").read_text(encoding="utf-8"))


def operation_fork(root: Path, operation_id: str) -> str:
    """The fork of a committed operation, from the state in the checkout."""
    if not _OPERATION.fullmatch(operation_id):
        raise ForkMismatch("invalid operation ID")
    operation = _read(root, "operations", operation_id)
    record = _read(root, "contributions", contribution_file_id(operation["contribution_id"]))
    return fork_of(record, operation)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m fork_writer", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    op = sub.add_parser("operation", help="check the input against a committed operation")
    op.add_argument("--operation-id", required=True)
    op.add_argument("--fork", required=True)
    rec = sub.add_parser("record", help="check the input against a contribution record file")
    rec.add_argument("--record", type=Path, required=True)
    rec.add_argument("--fork", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "operation":
            expected = operation_fork(Path.cwd(), args.operation_id)
        else:
            expected = fork_of(json.loads(args.record.read_text(encoding="utf-8")))
        check(args.fork, expected)
    except (OSError, ValueError, KeyError) as error:
        print(f"::error::{error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
