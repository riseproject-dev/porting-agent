# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""One-shot migration: four retry counters.

A contribution once counted its retries in ten counters, most of them for
one kind of failure. Four remain: `task_total`, `failed_tasks`, `test_reruns`
and `github_failures`. This migration rewrites the `budget` of every
contribution record that still holds an earlier counter, and the counter its
wait names:

* `budget.failed_tasks` is the largest of the streaks it replaces: the tasks
  in a row without an accepted patch (`no_progress_streak`), the planning
  runs without a usable plan (`planning_attempts`), the repair tasks of any
  one failing CI job (`clusters`), and the attempts of the requested task
  after its first (`active_task.attempt`);
* `budget.reruns.count` is the sum of the two rerun counts of the recorded
  head (`flaky` and `interrupted`);
* `budget.github_failures` is the count of failed reads of the upstream
  (`source_unavailable`), with the times of its first and last. The counts
  of failed calls (`fork_provisioning`, `github_calls`) are dropped: the step
  counts its failures again from zero;
* `pending_human_action.counter` names the one of the four that replaced the
  counter the wait named, so the resume of the wait starts that one again.

Nothing else changes: the state, the revision and the pending action are
kept. The migration job runs this file once and removes it in the commit
that publishes what it wrote (``migrate``).
"""
from __future__ import annotations

from pathlib import Path

import engine
import lifecycle
import schemas
import state

MIGRATION = "merge-retry-counters"


def earlier_shape(record: dict) -> bool:
    """Whether ``record`` still holds a counter the four replaced, in its
    budget or in the counter its wait names."""
    budget = record.get("budget")
    if not isinstance(budget, dict):
        return False
    reruns = budget.get("reruns")
    pending = record.get("pending_human_action")
    return bool(
        {"failed_tasks", "github_failures"} - set(budget)
        or set(budget) & {*engine.MERGED_STREAK_FIELDS, *engine.MERGED_READ_FIELDS,
                          *engine.MERGED_CALL_FIELDS}
        or (isinstance(reruns, dict) and (set(engine.MERGED_RERUN_FIELDS) & set(reruns)
                                          or "count" not in reruns))
        or (isinstance(pending, dict) and pending.get("counter") in engine.RETIRED_COUNTERS))


def migrate(root: Path, policy: dict, *, now: str, run: dict | None = None) -> list[str]:
    """Rewrite the records of the checkout ``root`` and return the state
    paths written. Raises ``state.StateError`` for a record that does not
    reach the current schema."""
    root = Path(root)
    store = state.StateStore(root, policy, run=run)
    for rel, record in state._read_kind(root, "contributions"):
        if not isinstance(record, dict) or not earlier_shape(record):
            continue
        try:
            new, added, removed = engine.with_defaults(record)
        except lifecycle.TransitionError as error:
            raise state.StateError(f"{rel}: {error}") from error
        new["updated_at"] = now
        problems = schemas.errors("contribution", new)
        problem = problems[0] if problems else engine.state_problem(new)
        if problem:
            raise state.StateError(f"{rel}: not migrated: {problem}")
        event = lifecycle._event(record, new, state.FIELD_MIGRATED, "migration", MIGRATION, now,
                                 False)
        budget = new["budget"]
        event["details"] = {
            "from_state": engine.state_key(record), "to_state": engine.state_key(new),
            "added": added, "removed": removed,
            "counters": {"task_total": budget["attempts_used"],
                         "failed_tasks": budget["failed_tasks"],
                         "test_reruns": budget["reruns"]["count"],
                         "github_failures": budget["github_failures"]["count"]},
            "pending_counter": (new.get("pending_human_action") or {}).get("counter")}
        schemas.validate("event", event)
        store.stage("contributions", new)
        store.stage("events", event)
    return store.write_staged()
