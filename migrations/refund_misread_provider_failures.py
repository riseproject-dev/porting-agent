# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""One-shot migration: tasks charged for a provider failure the controller misread.

Three defects made the controller charge ``failed_tasks`` (and the retry's
``task_total``) for a run that failed on the model provider, not on its task:

* a session the provider cut off mid-way on a refused request (credit
  balance) ended with no Result and was read as a failed task, before
  ``pipeline_failure.classify_provider_cut``;
* a run whose ``agent`` job GitHub listed with no steps, right after it
  ended, was not read for its provider refusal, before
  ``pipeline_failure.agent_steps_unlisted``;
* the gh-aw provider extension exited 1 after a clean session on the Google
  transport, so a staged Result was never pushed, before
  ``extensions/provider-credentials.ts`` kept the exit code of a session the
  provider answered.

``DEFECT_RUNS`` are the planner and worker runs that were charged this way
(each read from its agent log). For every record whose events charged one
of them, this migration refunds those charges. A record that waits for a
human because one of them exhausted ``failed_tasks``, with nothing but
reminders since, takes the resume of that wait: the state it leads to, the
revision bumped, the pending action cleared, and ``clean_head_ci_since`` as
``resume_handoff`` sets it. The controller then requests the task again.
The migration job runs this file once and removes it in the commit that
publishes what it wrote (``migrate``).
"""
from __future__ import annotations

import json
from pathlib import Path

import engine
import lifecycle
import schemas
import state

MIGRATION = "refund-misread-provider-failures"
KIND = "record_misread_provider_failures_refunded"
DEFECT_RUNS = frozenset({
    # provider cut off the session (credit balance)
    "47204421578", "47204427739", "47204432725",
    # provider refusal of a run listed without steps
    "47239632200", "47239634370", "47239636545",
    "47243999567", "47244003670", "47244008052",
    # provider extension exit code after a clean session
    "48186000019", "48187581075", "48189315843",
})
# The state the resume of a task_failed wait leads to, by human wait.
RESUME_TO = {"upstream_review.waiting_human": ("upstream_review", "fix_needed"),
             "handoff.waiting_human": ("handoff", "preparing")}


def events(root: Path, record: dict) -> list[dict]:
    directory = (Path(root) / state.STATE_ROOT / "events"
                 / record["contribution_id"].replace("/", "--"))
    paths = sorted(directory.glob("*.json")) if directory.is_dir() else []
    return [json.loads(p.read_text(encoding="utf-8")) for p in paths]


def migrate(root: Path, policy: dict, *, now: str, run: dict | None = None) -> list[str]:
    """Rewrite the records of the checkout ``root`` and return the state
    paths written."""
    root = Path(root)
    store = state.StateStore(root, policy, run=run)
    for rel, record in state._read_kind(root, "contributions"):
        if not isinstance(record, dict) or not record.get("contribution_id"):
            continue
        history = events(root, record)
        charged = [e for e in history
                   if str((e.get("details") or {}).get("worker_run")) in DEFECT_RUNS]
        if not charged:
            continue
        failed = sum("failed_tasks" in (e["details"].get("charged") or []) for e in charged)
        total = sum("task_total" in (e["details"].get("charged") or []) for e in charged)
        budget = dict(record["budget"],
                      failed_tasks=max(0, record["budget"]["failed_tasks"] - failed),
                      attempts_used=max(0, record["budget"]["attempts_used"] - total))
        new = dict(record, budget=budget, updated_at=now)
        key = engine.state_key(record)
        pending = record.get("pending_human_action") or {}
        last = history[-1] if history else {}
        # The wait is the one a defect run exhausted when nothing but its
        # reminders followed that run.
        since = max(e.get("sequence", 0) for e in charged)
        exhausted_by_defect = any(e.get("kind") == "exhaust_failed_tasks" for e in charged) \
            and all(e.get("kind") == "record_reminder" for e in history
                    if e.get("sequence", 0) > since)
        bumped = False
        if key in RESUME_TO and pending.get("kind") == "task_failed" and exhausted_by_defect \
                and not record.get("active_task"):
            phase, activity = RESUME_TO[key]
            new.update(phase=phase, activity=activity, pending_human_action=None,
                       revision=record["revision"] + 1)
            if phase == "handoff":
                new["clean_head_ci_since"] = now if record.get("clean_head_sha") else None
            bumped = True
        problems = schemas.errors("contribution", new)
        problem = problems[0] if problems else engine.state_problem(new)
        if problem:
            raise state.StateError(f"{rel}: not migrated: {problem}")
        event = lifecycle._event(record, new, KIND, "migration", MIGRATION, now, bumped)
        event["details"] = {
            "from_state": key, "to_state": engine.state_key(new),
            "refunded": {"failed_tasks": failed, "task_total": total},
            "worker_runs": sorted({str(e["details"]["worker_run"]) for e in charged}),
            "last_event": last.get("kind")}
        schemas.validate("event", event)
        store.stage("contributions", new)
        store.stage("events", event)
    return store.write_staged()
