# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""One-shot migration: requests stopped on a branch that did not read back.

Fork provisioning created the development branch of a new request and read
it back at once. GitHub may serve a ref it has just written from a replica
that does not hold it yet, and that read answered 404: the pass took it as
the definite failure `branch_conflict`, and the request waits in
`queued.waiting_human` with `provisioning_failed`. Provisioning now takes a
branch it wrote and cannot read back yet as `unconfirmed`, a temporary
failure tried again by the next pass (``provisioning.initialize``).

For every record that names no fork, waits in ``queued.waiting_human`` on
``provisioning_failed``, whose last event is
``require_provisioning_intervention`` with failure ``branch_conflict``, and
whose fork no other live contribution names (``provisioning.branch_user``,
the only other way a new request meets that failure), this migration does
what ``resume_provisioning`` does: it returns the request to
``queued.idle``, bumps the revision, clears the pending action and starts
``github_failures`` again, and records an event that says why. A branch
that really holds other work stops the next pass again. The migration job
runs this file once and removes it in the commit that publishes what it
wrote (``migrate``).
"""
from __future__ import annotations

import json
from pathlib import Path

import engine
import lifecycle
import provisioning
import schemas
import state

MIGRATION = "resume-provisioning-of-unread-new-branches"
KIND = "record_provisioning_readback_resume"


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
    records = [record for _, record in state._read_kind(root, "contributions")
               if isinstance(record, dict) and record.get("contribution_id")]
    for rel, record in state._read_kind(root, "contributions"):
        if not isinstance(record, dict) or not record.get("contribution_id"):
            continue
        pending = record.get("pending_human_action") or {}
        if engine.state_key(record) != "queued.waiting_human" or record.get("fork") \
                or pending.get("kind") != lifecycle.PROVISIONING_FAILED or record.get("active_task"):
            continue
        last = _last_event(root, record) or {}
        details = last.get("details") or {}
        if last.get("kind") != "require_provisioning_intervention" \
                or details.get("failure") != "branch_conflict":
            continue
        if provisioning.branch_user(provisioning.fork_name(record), record["contribution_id"],
                                    records):
            continue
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
            "why": "the development branch the pass had just created did not read back yet "
                   "and was taken as a branch conflict"}
        schemas.validate("event", event)
        store.stage("contributions", new)
        store.stage("events", event)
    return store.write_staged()
