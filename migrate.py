# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The migrations of the committed state (``.state``), as the migration job
of the controller runs them before anything reads the state.

``python -m migrate`` rewrites, in the checkout, every state file that a
reviewed migration of ``state`` selects, appends the event of each migration,
and prints the paths it wrote, one per line. It prints nothing when no file
awaits a migration.

* Idempotent: a migrated file is not selected again, so a second run writes
  nothing.
* One-way: a migration only rewrites the earlier shape into the current one,
  and the state publisher refuses a commit that writes the earlier shape again.
* Repeatable: it reads nothing but the checkout, so a run that failed, or
  whose commit was not published, is simply run again.

The job publishes the paths as one state-only commit on ``main`` and
launches the controller again; the reconcile job of that run is skipped. The legacy
text migration and the record migrations never share a commit: the run that
follows the first applies the second.
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path

import state
import state_commit
from common import load_policy, repository_root


def pending(root: Path, policy: dict) -> bool:
    """Whether a state file of the checkout awaits a migration. Raises
    ``state.StateError`` for a file no reviewed migration rewrites."""
    return bool(state.pending_text_migrations(root)
                or state.pending_record_migrations(root, policy))


def run(root: Path, policy: dict, *, now: str, run: dict | None = None) -> list[str]:
    """Apply the pending migrations to the checkout and return the paths
    written. Raises ``state.StateError`` for a file no reviewed migration
    rewrites, and when the checkout then differs from ``HEAD`` in any other
    state path, so nothing else rides in the migration commit."""
    written = state.apply_pending_text_migration(root, policy, now=now, run=run) \
        or state.apply_pending_record_migrations(root, policy, now=now, run=run)
    if written:
        try:
            changed = state_commit.records_from_checkout(root, "HEAD")
        except state_commit.PublishError as error:
            raise state.StateError(f"unrelated state mutation: {error}") from error
        if set(changed) != set(written):
            raise state.StateError(
                f"unrelated state paths: {sorted(set(changed) ^ set(written))}")
    return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m migrate")
    parser.add_argument("--root")
    args = parser.parse_args(argv)
    root = Path(args.root) if args.root else repository_root()
    try:
        written = run(root, load_policy(), now=datetime.now(timezone.utc).isoformat(),
                      run=state.run_from_env())
    except state.StateError as error:
        print(f"state migration refused: {error}", file=sys.stderr)
        return 1
    for path in written:
        print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
