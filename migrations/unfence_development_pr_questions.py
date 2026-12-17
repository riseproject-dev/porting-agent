# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""One-shot migration: questions on the development PR that nothing answered.

The development PR once sorted a comment that only asks a question out as an
explanation-only inquiry: ``record_explanation`` recorded it and set its id
among the processed ids, and nothing answered it. Every authorized comment
on the development PR is now review feedback that the worker judges, and
answers when it only asks a question (``answer_feedback``). The processed
ids still fence the questions recorded before, so they are never read again,
and the contribution waits at the gate with its question unanswered.

For every record in ``development`` or ``handoff`` with no task in flight,
this migration takes each ``record_explanation`` event recorded outside
``upstream_review``, reads the comment ids of its ``human_inquiry`` evidence,
and removes those ids from the processed ids of the record, so the next tick
reads the comments as review feedback on the head they name. It appends an
event naming the ids it released. The migration job runs this file once and
removes it in the commit that publishes what it wrote (``migrate``).
"""
from __future__ import annotations

import json
from pathlib import Path

import engine
import lifecycle
import schemas
import state

MIGRATION = "unfence-development-pr-questions"
KIND = "record_development_questions_released"
# The processed ids of the record, by the list of the inquiry evidence that
# holds the comments they fence.
FENCES = (("comments", "processed_review_comment_ids"),
          ("conversation_comments", "processed_pr_conversation_comment_ids"))


def _events(root: Path, record: dict) -> list[dict]:
    directory = Path(root) / state.STATE_ROOT / "events" / state.contribution_file_id(
        record["contribution_id"])
    paths = sorted(directory.glob("*.json")) if directory.is_dir() else []
    return [json.loads(path.read_text(encoding="utf-8")) for path in paths]


def _evidence(root: Path, evidence_id: str) -> dict:
    path = Path(root) / state.STATE_ROOT / "evidence" / f"{evidence_id}.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def fenced_questions(root: Path, record: dict) -> dict[str, list[int]]:
    """The ids that a ``record_explanation`` of the development PR fenced
    and the record still holds, by the field that holds them."""
    found: dict[str, list[int]] = {field: [] for _, field in FENCES}
    for event in _events(root, record):
        details = event.get("details") or {}
        if event.get("kind") != "record_explanation" \
                or str(details.get("from_state", "")).startswith("upstream_review."):
            continue
        data = _evidence(root, str(details.get("evidence_id"))).get("data") or {}
        for key, field in FENCES:
            for item in data.get(key) or []:
                cid = item.get("id")
                if cid in (record.get(field) or []) and cid not in found[field]:
                    found[field].append(cid)
    return {field: ids for field, ids in found.items() if ids}


def migrate(root: Path, policy: dict, *, now: str, run: dict | None = None) -> list[str]:
    """Rewrite the records of the checkout ``root`` and return the state
    paths written."""
    root = Path(root)
    store = state.StateStore(root, policy, run=run)
    for rel, record in state._read_kind(root, "contributions"):
        if not isinstance(record, dict) or not record.get("contribution_id"):
            continue
        if record.get("phase") not in ("development", "handoff") or record.get("active_task"):
            continue
        released = fenced_questions(root, record)
        if not released:
            continue
        new = dict(record, updated_at=now)
        for field, ids in released.items():
            new[field] = [cid for cid in record[field] if cid not in ids]
        problems = schemas.errors("contribution", new)
        problem = problems[0] if problems else engine.state_problem(new)
        if problem:
            raise state.StateError(f"{rel}: not migrated: {problem}")
        event = lifecycle._event(record, new, KIND, "migration", MIGRATION, now, False)
        event["details"] = {
            "from_state": engine.state_key(record), "to_state": engine.state_key(new),
            "released": released,
            "why": "a question on the development PR was recorded as an explanation-only "
                   "inquiry that nothing answered; it is read again as review feedback"}
        schemas.validate("event", event)
        store.stage("contributions", new)
        store.stage("events", event)
    return store.write_staged()
