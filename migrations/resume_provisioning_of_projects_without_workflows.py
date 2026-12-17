# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""One-shot migration: requests whose provisioning exhausted on failed reads.

Fork provisioning read the `contents/.github/workflows` listing of the fork
and took its 404 as a failed read, charged to `github_failures`. A project
with no `.github/workflows` directory answers 404 on every pass, so its
request exhausted the counter and waits in `queued.waiting_human` with
`provisioning_exhausted`. Provisioning now reads that 404 on a readable
branch as a project with no inherited workflow
(``provisioning.configure_inherited_workflows``).

For every record that waits in ``queued.waiting_human`` on
``provisioning_exhausted`` and whose last event is the exhaustion of failed
reads (``exhaust_github_failures`` with failure ``read``), this migration
does what ``resume_provisioning`` does: it returns the request to
``queued.idle``, bumps the revision, clears the pending action and starts
``github_failures`` again, refunding the charges the defect caused, and
records an event naming them. A read that still fails is counted again and
exhausts again. The migration job runs this file once and removes it in
the commit that publishes what it wrote (``migrate``).
"""
from __future__ import annotations

import json
from pathlib import Path

import engine
import lifecycle
import schemas
import state

MIGRATION = "resume-provisioning-of-projects-without-workflows"
KIND = "record_provisioning_read_refund"


def _last_event(root: Path, record: dict) -> dict | None:
    directory = Path(root) / state.STATE_ROOT / "events" / state.contribution_file_id(
        record["contribution_id"])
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
        pending = record.get("pending_human_action") or {}
        if engine.state_key(record) != "queued.waiting_human" \
                or pending.get("kind") != "provisioning_exhausted" or record.get("active_task"):
            continue
        last = _last_event(root, record) or {}
        details = last.get("details") or {}
        if last.get("kind") != "exhaust_github_failures" or details.get("failure") != "read":
            continue
        refunded = dict(record["budget"]["github_failures"])
        new = dict(record, activity="idle", pending_human_action=None,
                   revision=record["revision"] + 1, updated_at=now,
                   budget=dict(record["budget"],
                               github_failures=lifecycle.fresh_github_failures()))
        problems = schemas.errors("contribution", new)
        problem = problems[0] if problems else engine.state_problem(new)
        if problem:
            raise state.StateError(f"{rel}: not migrated: {problem}")
        event = lifecycle._event(record, new, KIND, "migration", MIGRATION, now, True)
        event["details"] = {
            "from_state": engine.state_key(record), "to_state": engine.state_key(new),
            "refunded": {"github_failures": refunded.get("count")},
            "why": "a 404 on the workflows listing of a project without "
                   ".github/workflows was counted as a failed read"}
        schemas.validate("event", event)
        store.stage("contributions", new)
        store.stage("events", event)
    return store.write_staged()
