# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""One-shot migration: no remote operation is open.

A separate workflow once made each remote effect (the development PR, the
tests of a head, the upstream branch, the submission package) from a durable
operation record under `.state/operations/`, and the contribution named its
open operation in `active_operation_id`. The controller now makes these
calls itself and stores nothing about one between two passes. This migration
rewrites what the earlier pipeline left:

* every operation record that is still open (`planned`, `applying` or
  `uncertain`) is closed as `failed`: no workflow will ever answer for it,
  and the next pass of the controller reads what exists and writes only what
  is absent;
* every contribution record loses `active_operation_id`, with the other
  fields the record migration retires;
* a `handoff_request` that names the operation of a posted submission
  package gets the URL of that comment (`comment_url`), which the reminders
  link and which was read from the operation before.

The operation records stay in the state as history. The migration job runs
this file once and removes it in the commit that publishes what it wrote
(``migrate``).
"""
from __future__ import annotations

import copy
import json
from pathlib import Path

import engine
import lifecycle
import schemas
import state
from common import STATE_ROOT, canonical_json

MIGRATION = "remove-operations"
FIELD = "active_operation_id"
# The statuses of an operation that no receipt closed.
OPEN = ("planned", "applying", "uncertain")


def closed(op: dict, now: str) -> dict | None:
    """The open operation ``op`` closed as failed, or ``None`` for one that
    is closed already."""
    if op.get("status") not in OPEN:
        return None
    return dict(copy.deepcopy(op), status="failed", updated_at=now)


def close_operations(root: Path, now: str) -> tuple[list[str], dict[str, list[str]],
                                                    dict[str, str]]:
    """Close every open operation record of the checkout. Returns the paths
    written, the ids closed, by contribution, and the comment URL each
    operation recorded, by operation id."""
    written: list[str] = []
    by_contribution: dict[str, list[str]] = {}
    urls: dict[str, str] = {}
    directory = Path(root) / STATE_ROOT / state.HISTORY_KIND
    for path in sorted(directory.glob("*.json")) if directory.is_dir() else ():
        rel = f"{STATE_ROOT}/{state.HISTORY_KIND}/{path.name}"
        if path.is_symlink() or not path.is_file():
            raise state.StateError(f"{rel}: not a regular file")
        try:
            op = json.loads(path.read_text(encoding="utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise state.StateError(f"{rel}: not UTF-8 JSON ({error})") from error
        url = ((op.get("external_ids") or {}).get("comment_url")
               if isinstance(op, dict) else None)
        if isinstance(url, str) and url:
            urls[str(op.get("operation_id"))] = url
        done = closed(op, now) if isinstance(op, dict) else None
        if done is None:
            continue
        path.write_text(canonical_json(done), encoding="utf-8")
        written.append(rel)
        by_contribution.setdefault(str(done.get("contribution_id")), []).append(
            str(done.get("operation_id")))
    return written, by_contribution, urls


def package_url(record: dict, urls: dict[str, str]) -> str | None:
    """The URL of the submission package the record's `handoff_request`
    names by its operation, when the request does not hold it yet."""
    request = record.get("handoff_request")
    if not isinstance(request, dict) or request.get("comment_url"):
        return None
    return urls.get(str(request.get("command_id")))


def migrate(root: Path, policy: dict, *, now: str, run: dict | None = None) -> list[str]:
    """Rewrite the operations and the records of the checkout ``root`` and
    return the state paths written. Raises ``state.StateError`` for a record
    that does not reach the current schema."""
    root = Path(root)
    written, closed_ids, urls = close_operations(root, now)
    store = state.StateStore(root, policy, run=run)
    for rel, record in state._read_kind(root, "contributions"):
        if not isinstance(record, dict):
            continue
        operations = closed_ids.get(record.get("contribution_id"), [])
        url = package_url(record, urls)
        if FIELD not in record and not operations and not url:
            continue
        try:
            new, added, removed = engine.with_defaults(record)
        except lifecycle.TransitionError as error:
            raise state.StateError(f"{rel}: {error}") from error
        if url:
            new["handoff_request"] = dict(new["handoff_request"], comment_url=url)
        new["updated_at"] = now
        problems = schemas.errors("contribution", new)
        problem = problems[0] if problems else engine.state_problem(new)
        if problem:
            raise state.StateError(f"{rel}: not migrated: {problem}")
        event = lifecycle._event(record, new, state.FIELD_MIGRATED, "migration", MIGRATION, now,
                                 False)
        event["details"] = {"from_state": engine.state_key(record),
                            "to_state": engine.state_key(new),
                            "added": added, "removed": removed,
                            "closed_operations": operations}
        schemas.validate("event", event)
        store.stage("contributions", new)
        store.stage("events", event)
    return written + store.write_staged()
