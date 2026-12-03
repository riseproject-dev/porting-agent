# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""One-shot migration: every task file names the run launched for its task.

The controller now records the id of the planner or worker run it launches
for a task as ``run_id`` of the task file (``task_launch``). The task files
committed before then carry none. This migration fills it, best effort, from
what the checkout already holds (a one-shot migration reads nothing else):

* a worker report or a worker question names its task and its run
  (``data.work.dedupe_key`` and ``data.work.worker_run_id``): that run;
* otherwise, in the event log of the contribution, the first Result
  (``cause.type`` ``result``) that follows the event that moved the
  contribution into an ``agent_running`` state for the task
  (``details.work``), before any later task: the run of that Result. A late
  effect (``record_late_effect``) answers an earlier task and is passed over;
* otherwise ``null``: the task was launched and its run is not known.

A task file that has a ``run_id`` key is left as it is. The migration job runs
this file once and removes it in the commit that publishes what it wrote
(``migrate``).
"""
from __future__ import annotations

import re
from pathlib import Path

import state
from common import STATE_ROOT

KIND = "task"
REPORT_KINDS = ("worker_report", "worker_question")
RUN_ID = re.compile(r"[1-9][0-9]{0,19}")
# A Result of an earlier task, recorded after a later task was allocated.
LATE = "record_late_effect"


def _run(value) -> str | None:
    value = str(value) if isinstance(value, (int, str)) else ""
    return value if RUN_ID.fullmatch(value) else None


def from_reports(evidence: list[dict]) -> dict[str, str]:
    """The run of each task a worker report or question names, by task id."""
    found: dict[str, str] = {}
    for record in evidence:
        if record.get("kind") not in REPORT_KINDS:
            continue
        work = (record.get("data") or {}).get("work") if isinstance(record.get("data"), dict) \
            else None
        if not isinstance(work, dict) or not isinstance(work.get("dedupe_key"), str):
            continue
        run = _run(work.get("worker_run_id"))
        if run:
            found.setdefault(work["dedupe_key"], run)
    return found


def from_events(events: list[dict]) -> dict[str, str]:
    """The run of the first Result after each task the events of one
    contribution start, by task id."""
    found: dict[str, str] = {}
    current = None
    for event in sorted(events, key=lambda e: e.get("sequence", -1)):
        cause = event.get("cause") if isinstance(event.get("cause"), dict) else {}
        details = event.get("details") if isinstance(event.get("details"), dict) else {}
        if cause.get("type") == "result":
            run = _run(cause.get("id"))
            if event.get("kind") != LATE and current and run:
                found.setdefault(current, run)
                current = None
            continue
        work = details.get("work")
        if isinstance(work, str) and str(details.get("to_state") or "").endswith(
                ".agent_running"):
            current = work
    return found


def run_ids(tasks: list[dict], evidence: list[dict],
            events: dict[str, list[dict]]) -> dict[str, str | None]:
    """The run id of each task file of ``tasks`` without one, by evidence
    id: ``None`` when nothing in the checkout names it."""
    reports = from_reports(evidence)
    by_events = {cid: from_events(log) for cid, log in events.items()}
    out: dict[str, str | None] = {}
    for task in tasks:
        if task.get("kind") != KIND or "run_id" in task:
            continue
        key = (task.get("data") or {}).get("dedupe_key")
        out[task["evidence_id"]] = reports.get(key) or by_events.get(
            str(task.get("contribution_id")), {}).get(key)
    return out


def _events(root: Path) -> dict[str, list[dict]]:
    events: dict[str, list[dict]] = {}
    directory = root / STATE_ROOT / "events"
    for folder in sorted(directory.iterdir()) if directory.is_dir() else ():
        if not folder.is_dir() or folder.is_symlink():
            continue
        for _, event in state._read_kind(root, f"events/{folder.name}"):
            if isinstance(event, dict) and isinstance(event.get("contribution_id"), str):
                events.setdefault(event["contribution_id"], []).append(event)
    return events


def migrate(root: Path, policy: dict, *, now: str, run: dict | None = None) -> list[str]:
    """Write ``run_id`` into every task file of the checkout ``root`` that
    has none, and return the state paths written."""
    root = Path(root)
    evidence = [record for _, record in state._read_kind(root, "evidence")
                if isinstance(record, dict)]
    tasks = [record for record in evidence if record.get("kind") == KIND]
    store = state.StateStore(root, policy, run=run)
    found = run_ids(tasks, evidence, _events(root))
    for task in tasks:
        if task.get("evidence_id") in found:
            store.stage("evidence", dict(task, run_id=found[task["evidence_id"]]))
    return store.write_staged()
