# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""One-shot migration: clean heads whose dispatched CI reran jobs a debug commit removed.

The build of the upstream branch took the CI of the candidate head for the
clean head only when its debug commits add workflows. When they change one
(a job removed for a retired runner, a trigger, a job that needs a secret
the fork lacks), the build dispatched the clean head's own version of the
workflow, which runs the removed jobs again. Those jobs are interrupted on
every rerun, so the wait asked a human with ``ci_interrupted``, and a resume
observes the same run again. The build now also takes the CI of the
candidate head when the debug commits change workflows only
(``handoff.debug_workflows_only``).

For every record that waits in ``handoff.waiting_human`` on
``ci_interrupted`` at the tests of the clean head (a clean head is recorded,
its CI was dispatched or found, and no CI evidence of it passed), this
migration returns it to ``handoff.preparing`` at the upstream branch step
(the clean head, its dispatch and its wait are cleared), bumps the revision
and clears the pending action, so the controller builds the upstream branch
again. The build is idempotent: the reviewed series rebuilds to the same
clean head and nothing is written; a clean head whose debug commits change
more than workflows is dispatched again, finds its existing run and asks a
human again. The migration job runs this file once and removes it in the
commit that publishes what it wrote (``migrate``).
"""
from __future__ import annotations

from pathlib import Path

import engine
import lifecycle
import schemas
import state

MIGRATION = "rebuild-clean-head-of-debug-workflow-changes"
KIND = "record_clean_head_rebuild_requested"
DISPATCHED = ("dispatched:", "exists:")


def migrate(root: Path, policy: dict, *, now: str, run: dict | None = None) -> list[str]:
    """Rewrite the records of the checkout ``root`` and return the state
    paths written."""
    root = Path(root)
    store = state.StateStore(root, policy, run=run)
    for rel, record in state._read_kind(root, "contributions"):
        if not isinstance(record, dict) or not record.get("contribution_id"):
            continue
        pending = record.get("pending_human_action") or {}
        dispatch = record.get("clean_head_ci_dispatch") or {}
        if engine.state_key(record) != "handoff.waiting_human" \
                or pending.get("kind") != "ci_interrupted" \
                or not record.get("clean_head_sha") \
                or not str(dispatch.get("reason") or "").startswith(DISPATCHED) \
                or record.get("clean_head_ci_evidence_id") or record.get("active_task"):
            continue
        new = dict(record, phase="handoff", activity="preparing", pending_human_action=None,
                   revision=record["revision"] + 1, clean_head_sha=None,
                   clean_head_ci_dispatch=None, clean_head_ci_since=None, updated_at=now)
        problems = schemas.errors("contribution", new)
        problem = problems[0] if problems else engine.state_problem(new)
        if problem:
            raise state.StateError(f"{rel}: not migrated: {problem}")
        event = lifecycle._event(record, new, KIND, "migration", MIGRATION, now, True)
        event["details"] = {
            "from_state": engine.state_key(record), "to_state": engine.state_key(new),
            "clean_head": record.get("clean_head_sha"), "dispatch": dispatch.get("reason"),
            "workflow": dispatch.get("workflow")}
        schemas.validate("event", event)
        store.stage("contributions", new)
        store.stage("events", event)
    return store.write_staged()
