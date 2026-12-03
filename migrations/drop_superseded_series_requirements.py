# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""One-shot migration: series requirements of a replaced plan.

``admit_development`` once kept every pending feedback of the record, so the
``series_requirements`` evidence measured against the plan a refresh replaced
stayed pending: the next task carried a requirement the admitted plan no
longer records, and the worker gate refused every series that left it unmet.

This migration drops, from the pending feedback of every development record
without a requested task, the ``series_requirements`` evidence collected
before the plan the record names. A record that waits for a human on a
worker question that names such evidence, and holds no other pending
feedback, returns to ``development.waiting_ci``: the observation measures the
recorded head against the admitted plan when CI passed on it. The revision
is kept. The migration job runs this file once and removes it in the commit
that publishes what it wrote (``migrate``).
"""
from __future__ import annotations

import json
from pathlib import Path

import engine
import lifecycle
import schemas
import state

MIGRATION = "drop-superseded-series-requirements"
KIND = "record_series_requirements_superseded"


def superseded(record: dict, evidence: dict[str, dict]) -> list[str]:
    """The pending ``series_requirements`` evidence of ``record`` collected
    before its plan was."""
    plan = evidence.get(record.get("plan_evidence_id") or "") or {}
    since = plan.get("collected_at")
    if plan.get("kind") != "plan" or not isinstance(since, str):
        return []
    out = []
    for evidence_id in record.get("pending_feedback_evidence_ids") or []:
        found = evidence.get(evidence_id) or {}
        at = found.get("collected_at")
        if found.get("kind") == "series_requirements" and isinstance(at, str) and at < since:
            out.append(evidence_id)
    return out


def last_event(root: Path, record: dict) -> dict:
    directory = (Path(root) / state.STATE_ROOT / "events"
                 / record["contribution_id"].replace("/", "--"))
    paths = sorted(directory.glob("*.json")) if directory.is_dir() else []
    return json.loads(paths[-1].read_text(encoding="utf-8")) if paths else {}


def migrate(root: Path, policy: dict, *, now: str, run: dict | None = None) -> list[str]:
    """Rewrite the records of the checkout ``root`` and return the state
    paths written."""
    root = Path(root)
    store = state.StateStore(root, policy, run=run)
    evidence = {item["evidence_id"]: item for _, item in state._read_kind(root, "evidence")
                if isinstance(item, dict) and isinstance(item.get("evidence_id"), str)}
    for rel, record in state._read_kind(root, "contributions"):
        if not isinstance(record, dict) or record.get("phase") != "development" \
                or record.get("active_task"):
            continue
        dropped = superseded(record, evidence)
        if not dropped:
            continue
        new = dict(record, updated_at=now, pending_feedback_evidence_ids=[
            i for i in record["pending_feedback_evidence_ids"] if i not in dropped])
        asked = last_event(root, record)
        question = str((asked.get("details") or {}).get("question") or "")
        if engine.state_key(record) == "development.waiting_human" \
                and (record.get("pending_human_action") or {}).get("kind") == "answer_question" \
                and asked.get("kind") == "require_clarification" \
                and any(i in question for i in dropped) \
                and not new["pending_feedback_evidence_ids"] \
                and (record.get("fork") or {}).get("head_sha"):
            new.update(activity="waiting_ci", pending_human_action=None)
        problems = schemas.errors("contribution", new)
        problem = problems[0] if problems else engine.state_problem(new)
        if problem:
            raise state.StateError(f"{rel}: not migrated: {problem}")
        event = lifecycle._event(record, new, KIND, "migration", MIGRATION, now, False)
        event["details"] = {
            "from_state": engine.state_key(record), "to_state": engine.state_key(new),
            "superseded_series_requirements": dropped[:8],
            "plan_evidence_id": record["plan_evidence_id"],
            "head": (record.get("fork") or {}).get("head_sha")}
        schemas.validate("event", event)
        store.stage("contributions", new)
        store.stage("events", event)
    return store.write_staged()
