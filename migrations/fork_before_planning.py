# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""One-shot migration: the fork is provisioned before planning.

A separate workflow once provisioned the fork after the plan, in a phase of
its own (`provisioning`), through a `fork_provision` operation. The
controller now creates the fork itself, from `queued.provisioning`, before
the planner runs. This migration rewrites what the earlier pipeline left:

* a record in `provisioning.idle` goes to `queued.idle`, and one in
  `provisioning.waiting_human` to `queued.waiting_human`, where the pending
  action takes its current name and counter;
* a record in a state of planning that names no fork goes to `queued.idle`;
* each of them drops its requested task and the plan it was admitted with:
  the request is provisioned, then planned again;
* a `previous_phase` of `provisioning` becomes `queued`;
* every `fork_provision` operation that is still open (`planned`,
  `applying` or `uncertain`) is closed as `failed`, since no workflow will
  ever answer for it, and the record that names it is released.

The migration job runs it once and removes this file in the commit that
publishes what it wrote (``migrate``).
"""
from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import engine
import lifecycle
import recovery
import schemas
import state

MIGRATION = "fork-before-planning"
MIGRATED = "record_moved_before_planning"

# The states of the retired phase, and the state each record in one goes to.
STATES = {
    "provisioning.idle": "queued.idle",
    "provisioning.waiting_human": "queued.waiting_human",
}
# The pending actions of the retired wait, each with its replacement and the
# counter the replacement names.
PENDING_KINDS = {
    "provisioning_launch_exhausted": (lifecycle.PROVISIONING_EXHAUSTED, "fork_provisioning"),
    "provisioning_operation_failed": (lifecycle.PROVISIONING_FAILED, None),
}
# What the plan admitted, which a request that is planned again names no more.
ADMITTED_PLAN: dict[str, Any] = {"plan_evidence_id": None, "admission_class": None,
                                 "scope_paths": None, "scope_coverage_complete": False}


def moved(record: dict) -> tuple[dict, list[str], list[str]]:
    """``record`` in the state before planning it is provisioned from, with
    what was added and removed (both empty for a record that is not
    moved)."""
    new = copy.deepcopy(record)
    added: list[str] = []
    removed: list[str] = []
    key = engine.state_key(new)
    target = STATES.get(key)
    if target is None and new.get("phase") == "planning" and not new.get("fork") \
            and key in lifecycle.LIFECYCLE:
        target = "queued.idle"
    if target:
        removed.append(f"state {key}")
        added.append(f"state {target}")
        new["phase"], new["activity"] = target.split(".")
        if new.get("active_task") is not None:
            removed.append("active_task")
        new["active_task"] = None
        pending = new.get("pending_human_action")
        if target == "queued.idle":
            if pending is not None:
                removed.append("pending_human_action")
            new["pending_human_action"] = None
        elif isinstance(pending, dict) and pending.get("kind") in PENDING_KINDS:
            kind, counter = PENDING_KINDS[pending["kind"]]
            removed.append(f"pending_human_action.kind {pending['kind']}")
            new["pending_human_action"] = dict(pending, kind=kind, counter=counter)
            added.append(f"pending_human_action.kind {kind}")
        for name, value in ADMITTED_PLAN.items():
            if name in new and new[name] != value:
                new[name] = copy.deepcopy(value)
                removed.append(name)
    if new.get("previous_phase") == "provisioning":
        new["previous_phase"] = "queued"
        removed.append("previous_phase provisioning")
        added.append("previous_phase queued")
    return new, added, removed


def closed(op: dict, now: str) -> dict | None:
    """The open `fork_provision` operation ``op`` closed as failed, or
    ``None`` for any other operation. An `uncertain` one has no row that
    fails it without a command: no workflow will discover its effect, and
    the provisioning pass reuses a fork it may have created."""
    if op.get("kind") != "fork_provision" or op.get("status") not in recovery.OPEN:
        return None
    if op["status"] in ("planned", "applying"):
        return recovery.fold_failure_receipt(op, external_ids={}, now=now)
    new = dict(copy.deepcopy(op), status="failed", updated_at=now)
    schemas.validate("operation", new)
    return new


def migrate(root: Path, policy: dict, *, now: str, run: dict | None = None) -> list[str]:
    """Rewrite the records and operations of the checkout ``root`` and
    return the state paths written. Raises ``state.StateError`` for a record
    that does not reach the current schema."""
    root = Path(root)
    store = state.StateStore(root, policy, run=run)
    released: dict[str, list[str]] = {}
    for rel, op in state._read_kind(root, "operations"):
        done = closed(op, now) if isinstance(op, dict) else None
        if done is not None:
            store.stage("operations", done)
            released.setdefault(done["contribution_id"], []).append(done["operation_id"])
    for rel, record in state._read_kind(root, "contributions"):
        if not isinstance(record, dict):
            continue
        new, added, removed = moved(record)
        operations = released.get(record.get("contribution_id"), [])
        if new.get("active_operation_id") in operations:
            new["active_operation_id"] = None
            removed.append("active_operation_id")
        if not (added or removed or operations):
            continue
        try:
            # The fields the strict schema requires of the moved record.
            new, more_added, more_removed = engine.with_defaults(new)
        except lifecycle.TransitionError as error:
            raise state.StateError(f"{rel}: {error}") from error
        new["updated_at"] = now
        problems = schemas.errors("contribution", new)
        problem = problems[0] if problems else engine.state_problem(new)
        if problem:
            raise state.StateError(f"{rel}: not migrated before planning: {problem}")
        event = lifecycle._event(record, new, MIGRATED, "migration", MIGRATION, now, False)
        event["details"] = {"from_state": engine.state_key(record),
                            "to_state": engine.state_key(new),
                            "added": added + more_added, "removed": removed + more_removed,
                            "closed_operations": operations}
        schemas.validate("event", event)
        store.stage("contributions", new)
        store.stage("events", event)
    return store.write_staged()
