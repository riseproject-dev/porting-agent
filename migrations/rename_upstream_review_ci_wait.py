# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""One-shot migration: the wait for upstream CI and review is now named
``upstream_review.waiting_ci_or_review``.

A record whose state is still ``upstream_review.waiting_ci`` takes the new
activity name. Nothing else changes: the state is the same, so its revision,
its evidence and its observations are kept, and a command that names
the current revision still applies. The migration job runs this file once
and removes it in the commit that publishes what it wrote (``migrate``).
"""
from __future__ import annotations

from pathlib import Path

import engine
import lifecycle
import schemas
import state

MIGRATION = "rename-upstream-review-ci-wait"
KIND = "record_state_renamed"
OLD, NEW = "upstream_review.waiting_ci", "upstream_review.waiting_ci_or_review"


def migrate(root: Path, policy: dict, *, now: str, run: dict | None = None) -> list[str]:
    """Rewrite the records of the checkout ``root`` and return the state
    paths written."""
    root = Path(root)
    store = state.StateStore(root, policy, run=run)
    for rel, record in state._read_kind(root, "contributions"):
        if not isinstance(record, dict) or not record.get("contribution_id"):
            continue
        if f"{record.get('phase')}.{record.get('activity')}" != OLD:
            continue
        new = dict(record, activity=NEW.split(".", 1)[1], updated_at=now)
        problems = schemas.errors("contribution", new)
        problem = problems[0] if problems else engine.state_problem(new)
        if problem:
            raise state.StateError(f"{rel}: not migrated: {problem}")
        event = lifecycle._event(record, new, KIND, "migration", MIGRATION, now, False)
        event["details"] = {"from_state": OLD, "to_state": NEW}
        schemas.validate("event", event)
        store.stage("contributions", new)
        store.stage("events", event)
    return store.write_staged()
