# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""One-shot migration: the automatic part of the submission is one state.

The submission once went through five states between the command of the
submission gate and the wait for the upstream PR: `handoff.review_due`,
`handoff.agent_running`, `handoff.building_upstream_branch`,
`handoff.waiting_ci` and `handoff.preparing_submission`. They are one state
now, `handoff.preparing`, and the step that is due follows from what the
record holds (``lifecycle.submission_step``): the requested task, the
accepted rewrite, the clean head, and the evidence of its tests.

This migration moves every contribution record in one of the five states to
`handoff.preparing` and changes no other field of what the record holds of
the submission. A record that was in `handoff.preparing_submission` holds no
evidence of the tests of its clean head under the new field: the next pass
reads the tests of that head again and records them before it posts the
package.

The migration job runs this file once and removes it in the commit that
publishes what it wrote (``migrate``).
"""
from __future__ import annotations

from pathlib import Path

import engine
import lifecycle
import schemas
import state

MIGRATION = "merge-handoff-states"
# The states the submission no longer has.
MERGED = ("handoff.review_due", "handoff.agent_running", "handoff.building_upstream_branch",
          "handoff.waiting_ci", "handoff.preparing_submission")


def moved(record: dict) -> tuple[dict, list[str], list[str]] | None:
    """The record of a merged state in `handoff.preparing`, with the names
    the record migration added and removed, or ``None`` for a record in any
    other state. Raises ``lifecycle.TransitionError`` for a retired field
    that is set."""
    if engine.state_key(record) not in MERGED:
        return None
    new, added, removed = engine.with_defaults(record)
    new["phase"], new["activity"] = lifecycle.SUBMISSION_PREPARING.split(".")
    return new, added, removed


def migrate(root: Path, policy: dict, *, now: str, run: dict | None = None) -> list[str]:
    """Move the records of the checkout ``root`` and return the state paths
    written. Raises ``state.StateError`` for a record that does not reach
    the current schema."""
    root = Path(root)
    store = state.StateStore(root, policy, run=run)
    for rel, record in state._read_kind(root, "contributions"):
        if not isinstance(record, dict):
            continue
        try:
            result = moved(record)
        except lifecycle.TransitionError as error:
            raise state.StateError(f"{rel}: {error}") from error
        if result is None:
            continue
        new, added, removed = result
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
                            "step": lifecycle.submission_step(new)}
        schemas.validate("event", event)
        store.stage("contributions", new)
        store.stage("events", event)
    return store.write_staged()
