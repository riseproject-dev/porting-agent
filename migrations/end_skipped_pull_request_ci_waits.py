# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""One-shot migration: end the waits a skipped pull request run caused.

A workflow that skips every job of a pull request from its own repository
(and runs them on the push to the branch instead) gave the development pull
request a run whose jobs all skipped. The controller read only that run, so
the head took ``require_head_ci`` with the single problem "no job executed
on this head". The snapshot now reads the push run of that workflow in its
place (``collect._push_run_in_place_of``). A record that waits this way, and
is not paused, returns to ``development.waiting_ci`` the way ``resume_ci``
returns it, at a new revision with the pending action cleared; the next tick
reads CI on the head again. The migration job runs this file once and
removes it in the commit that publishes what it wrote (``migrate``).
"""
from __future__ import annotations

import json
from pathlib import Path

import engine
import lifecycle
import schemas
import state

MIGRATION = "end-skipped-pull-request-ci-waits"
KIND = "record_skipped_pull_request_ci_wait_ended"
PROBLEMS = ["no job executed on this head"]


def _last_event(root: Path, record: dict) -> dict | None:
    directory = root / state.STATE_ROOT / "events" / state.contribution_file_id(record["contribution_id"])
    paths = sorted(directory.glob("*.json")) if directory.is_dir() else []
    return json.loads(paths[-1].read_text(encoding="utf-8")) if paths else None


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
        if key != "development.waiting_human" or record.get("paused") \
                or pending.get("kind") != lifecycle.HEAD_CI_MISSING_ACTION:
            continue
        last = _last_event(root, record) or {}
        details = last.get("details") or {}
        if last.get("kind") != "require_head_ci" or details.get("problems") != PROBLEMS:
            continue
        new = dict(record, activity="waiting_ci", pending_human_action=None,
                   revision=record["revision"] + 1, updated_at=now)
        problems = schemas.errors("contribution", new)
        problem = problems[0] if problems else engine.state_problem(new)
        if problem:
            raise state.StateError(f"{rel}: not migrated: {problem}")
        event = lifecycle._event(record, new, KIND, "migration", MIGRATION, now, True)
        event["details"] = {"from_state": key, "to_state": engine.state_key(new),
                            "head": details.get("head"), "evidence_id": details.get("evidence_id")}
        schemas.validate("event", event)
        store.stage("contributions", new)
        store.stage("events", event)
    return store.write_staged()
