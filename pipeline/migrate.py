# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The migrations of the committed state (``.state``), as the migration job
of the controller runs them before anything reads the state.

``python -m pipeline.migrate`` rewrites, in the checkout, every state file a migration
selects and prints the paths it changed, one per line. It prints nothing when
no migration is pending.

A change of the shape of the state ships with a one-shot migration: a module
``migrations/<name>.py`` of the checkout, with
``migrate(root, policy, *, now, run)``, which rewrites the state (and appends
the events that record it) and returns the state paths it wrote. Only the
files of a kind the state no longer has (``state.retired_path``) may be
deleted, and the paths it returns name them too. It runs
once: after it ran, this module removes its file, and
``tests/test_migration_<name>.py`` beside it, from the checkout, and the job
publishes the state it wrote and the removal as one commit. No later run
finds it. While one exists, the state awaits it. No other code reads an
earlier shape: the pipeline reads the current shape only.

A migration is one-way (it only rewrites an earlier shape into the current
one) and repeatable: it reads the checkout and, when its ``migrate`` takes an
``api`` argument, GitHub through the read-only client it is given
(``collect.Api`` with the control App token the migration job mints once,
``MIGRATION_TOKEN_ENV``), never writing anything there, so a run that failed,
or whose commit was not published, is simply run again.

The job publishes the paths as one commit on ``main`` and launches the
controller again; the reconcile job of that run is skipped.
"""

from __future__ import annotations

import argparse
import importlib.util
import inspect
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from pipeline import state, state_commit
from pipeline.common import load_policy, repository_root

# The environment variable that holds the token a migration reads GitHub
# with: the control App token the migration job mints once. A migration that
# reads GitHub fails without it; no other token is ever used.
MIGRATION_TOKEN_ENV = "PORTING_MIGRATION_TOKEN"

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


def reads_github(module) -> bool:
    """Whether the migration ``module`` reads GitHub: its ``migrate`` takes
    an ``api`` argument."""
    return "api" in inspect.signature(module.migrate).parameters


def migration_api():
    """The read-only GitHub client of a migration, with the token of
    ``MIGRATION_TOKEN_ENV``; without that token a migration that reads
    GitHub cannot run."""
    from pipeline import collect

    token = os.environ.get(MIGRATION_TOKEN_ENV)
    if not token:
        raise state.StateError(f"a migration reads GitHub and {MIGRATION_TOKEN_ENV} is not set")
    return collect.Api(token, cache=False)


def run_one_shot(root: Path, policy: dict, *, now: str, run: dict | None = None,
                 api=None, offline: bool = False) -> tuple[list[str], list[str]]:
    """Run every one-shot migration of the checkout and remove each, with
    its test, from the checkout. Returns the state paths written and the
    files removed. A migration that reads GitHub (``reads_github``) gets
    ``api``, or the client of ``migration_api`` when none is given; with
    ``offline`` (``state validate`` of a checkout, which has no token) it
    gets ``None`` and rewrites what the checkout holds without reading
    GitHub, so the shapes it writes are validated."""
    root = Path(root)
    written: list[str] = []
    removed: list[str] = []
    for path in one_shot(root):
        module = load(root, path)
        extra = {}
        if reads_github(module):
            if api is None and not offline:
                api = migration_api()
            extra["api"] = api
        written.extend(p for p in module.migrate(root, policy, now=now, run=run, **extra)
                       if p not in written)
        for gone in (path, TEST.format(name=Path(path).stem)):
            if (root / gone).is_file():
                (root / gone).unlink()
                removed.append(gone)
    return written, removed


def pending(root: Path, policy: dict) -> bool:
    """Whether the checkout awaits a migration: a one-shot migration that
    has not run."""
    return bool(one_shot(root))


def run(root: Path, policy: dict, *, now: str, run: dict | None = None,
        api=None) -> list[str]:
    """Apply the pending migrations to the checkout and return the paths
    changed: the state paths written (a state file of a retired kind the
    migration deleted is among them, ``state.retired_path``), then the
    one-shot migration files removed. Raises ``state.StateError`` when the checkout then differs from
    ``HEAD`` in any other state path, so nothing else rides in the migration
    commit."""
    written, removed = run_one_shot(root, policy, now=now, run=run, api=api)
    if written or removed:
        try:
            changed = state_commit.records_from_checkout(root, "HEAD", retired=True)
        except state_commit.PublishError as error:
            raise state.StateError(f"unrelated state mutation: {error}") from error
        changed = set(changed) | set(state_commit.retired_from_checkout(root))
        if changed != set(written):
            raise state.StateError(
                f"unrelated state paths: {sorted(set(changed) ^ set(written))}")
    return written + removed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m pipeline.migrate")
    parser.add_argument("--root")
    parser.add_argument("--pending", action="store_true",
                        help="print true when a one-shot migration awaits, false otherwise")
    args = parser.parse_args(argv)
    root = Path(args.root) if args.root else repository_root()
    if args.pending:
        print(str(pending(root, {})).lower())
        return 0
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
