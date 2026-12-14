# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""One-shot migration: tasks charged because the Result handover was skipped.

The worker's ``push`` job (and the planner's ``record`` job) ran only when
every job before it succeeded. When Pi exited with code 1 after a session
the model answered, the agent job failed, GitHub skipped the job that hands
the staged Result to the controller, and the controller charged
``failed_tasks`` (and the retry's ``task_total``) for a task without a
Result. Those jobs now run on ``!cancelled()``.

``DEFECT_RUNS`` are the worker runs charged this way: each staged a Result
(``safe_outputs`` succeeded with one upload) and its ``push`` job was
skipped. For every record whose events charged one of them, this migration
refunds those charges. A record waiting in ``development.waiting_human`` on
``task_failed`` because one of them exhausted ``failed_tasks``, with nothing
but reminders since, takes the resume of that wait
(``resume_development``): ``development.fix_needed`` at a new revision with
the pending action cleared. The controller then requests the task again.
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

MIGRATION = "refund-skipped-result-handover"
KIND = "record_skipped_result_handover_refunded"
DEFECT_RUNS = frozenset({"49316805289", "49319443958", "49322206485"})
RESUME_TO = {"development.waiting_human": ("development", "fix_needed")}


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
        since = max(e.get("sequence", 0) for e in charged)
        exhausted_by_defect = any(e.get("kind") == "exhaust_failed_tasks" for e in charged) \
            and all(e.get("kind") == "record_reminder" for e in history
                    if e.get("sequence", 0) > since)
        bumped = False
        if key in RESUME_TO and pending.get("kind") == "task_failed" and exhausted_by_defect \
                and not record.get("active_task") and not record.get("paused"):
            phase, activity = RESUME_TO[key]
            new.update(phase=phase, activity=activity, pending_human_action=None,
                       revision=record["revision"] + 1)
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
