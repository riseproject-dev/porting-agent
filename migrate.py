# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The migrations of the committed state (``.state``), as the migration job
of the controller runs them before anything reads the state.

``python -m migrate`` rewrites, in the checkout, every state file a migration
selects, appends the event of each migration, and prints the paths it
changed, one per line. It prints nothing when no migration is pending.

Two kinds of migration exist:

* A one-shot migration is a module ``migrations/<name>.py`` of the checkout,
  with ``migrate(root, policy, *, now, run)``, which rewrites the state and
  returns the state paths it wrote. It runs once: after it ran, this module
  removes its file, and ``tests/test_migration_<name>.py`` beside it, from
  the checkout, and the job publishes the state it wrote and the removal as
  one commit. No later run finds it. While one exists, the state awaits it.
* The migrations of ``state`` select a file by its shape. They are
  idempotent: a migrated file is not selected again.

Every migration is one-way (it only rewrites an earlier shape into the
current one) and repeatable: it reads nothing but the checkout, so a run that
failed, or whose commit was not published, is simply run again.

The job publishes the paths as one commit on ``main`` and launches the
controller again; the reconcile job of that run is skipped. The one-shot
migrations, the legacy text migration and the record migrations never share a
commit: the run that follows one applies the next.
"""

from __future__ import annotations

import argparse
import importlib.util
import sys
from datetime import datetime, timezone
from pathlib import Path

import state
import state_commit
from common import load_policy, repository_root

# Where the one-shot migrations of a checkout are, and the test of each.
DIRECTORY = "migrations"
TEST = "tests/test_migration_{name}.py"


def one_shot(root: Path) -> list[str]:
    """The one-shot migrations of the checkout, as paths, in name order."""
    directory = Path(root) / DIRECTORY
    if not directory.is_dir():
        return []
    paths = sorted(f"{DIRECTORY}/{path.name}" for path in directory.glob("*.py"))
    bad = [path for path in paths if not state.MIGRATION_FILE.fullmatch(path)]
    if bad:
        raise state.StateError(f"{bad[0]}: not the name of a one-shot migration")
    return paths


def load(root: Path, path: str):
    """The module of the one-shot migration ``path`` of the checkout."""
    spec = importlib.util.spec_from_file_location(f"migration_{Path(path).stem}", Path(root) / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if not callable(getattr(module, "migrate", None)):
        raise state.StateError(f"{path}: a one-shot migration defines migrate()")
    return module


def run_one_shot(root: Path, policy: dict, *, now: str, run: dict | None = None
                 ) -> tuple[list[str], list[str]]:
    """Run every one-shot migration of the checkout and remove each, with
    its test, from the checkout. Returns the state paths written and the
    files removed."""
    root = Path(root)
    written: list[str] = []
    removed: list[str] = []
    for path in one_shot(root):
        written.extend(p for p in load(root, path).migrate(root, policy, now=now, run=run)
                       if p not in written)
        for gone in (path, TEST.format(name=Path(path).stem)):
            if (root / gone).is_file():
                (root / gone).unlink()
                removed.append(gone)
    return written, removed


def pending(root: Path, policy: dict) -> bool:
    """Whether the checkout awaits a migration: a one-shot migration that
    has not run, or a state file a migration of ``state`` selects. Raises
    ``state.StateError`` for a file no reviewed migration rewrites."""
    return bool(one_shot(root) or state.pending_text_migrations(root)
                or state.pending_record_migrations(root, policy))


def run(root: Path, policy: dict, *, now: str, run: dict | None = None) -> list[str]:
    """Apply the pending migrations to the checkout and return the paths
    changed: the state paths written, then the one-shot migration files
    removed. Raises ``state.StateError`` for a file no reviewed migration
    rewrites, and when the checkout then differs from ``HEAD`` in any other
    state path, so nothing else rides in the migration commit."""
    written, removed = run_one_shot(root, policy, now=now, run=run)
    if not removed:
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
    return written + removed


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
