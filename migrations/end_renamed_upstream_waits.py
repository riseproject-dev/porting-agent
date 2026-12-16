# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""One-shot migration: end the waits a renamed upstream repository caused.

The controller took ``require_renamed_upstream`` when GitHub answered for
the recorded repository id under another name, and the contribution waited
for a human (``upstream_unavailable`` with no counter) until it was
abandoned. The record now follows the new name (``upstream_renamed``), and
that row is gone. A record that waits this way, and is not paused, returns
to the state the resume of its wait returns to, at a new revision with the
pending action cleared; the next tick reads the upstream under its new name
and follows it. The migration job runs this file once and removes it in the
commit that publishes what it wrote (``migrate``).
"""
from __future__ import annotations

from pathlib import Path

import engine
import lifecycle
import schemas
import state

MIGRATION = "end-renamed-upstream-waits"
KIND = "record_renamed_upstream_wait_ended"


def migrate(root: Path, policy: dict, *, now: str, run: dict | None = None) -> list[str]:
    """Rewrite the records of the checkout ``root`` and return the state
    paths written."""
    root = Path(root)
    store = state.StateStore(root, policy, run=run)
    for rel, record in state._read_kind(root, "contributions"):
        if not isinstance(record, dict) or not record.get("contribution_id"):
            continue
        key = engine.state_key(record)
        pending = record.get("pending_human_action") or {}
        if key not in lifecycle.UPSTREAM_READ_RESUMES or record.get("paused") \
                or pending.get("kind") != lifecycle.UPSTREAM_UNAVAILABLE \
                or pending.get("counter") is not None:
            continue
        phase, activity = lifecycle.UPSTREAM_READ_RESUMES[key].split(".")
        new = dict(record, phase=phase, activity=activity, pending_human_action=None,
                   revision=record["revision"] + 1, updated_at=now)
        problems = schemas.errors("contribution", new)
        problem = problems[0] if problems else engine.state_problem(new)
        if problem:
            raise state.StateError(f"{rel}: not migrated: {problem}")
        event = lifecycle._event(record, new, KIND, "migration", MIGRATION, now, True)
        event["details"] = {"from_state": key, "to_state": engine.state_key(new)}
        schemas.validate("event", event)
        store.stage("contributions", new)
        store.stage("events", event)
    return store.write_staged()
