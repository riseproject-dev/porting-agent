# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""One-shot migration: clean heads asked of a human for CI that only a debug workflow ran.

The build of the upstream branch reported CI on the clean head as one that
cannot be dispatched when the workflow of the recorded CI run was added by a
debug commit, so it does not exist at the clean head, and the wait asked a
human at once (``clean_head_ci_missing``). A resume observes CI again and asks
again, since the recorded dispatch is unchanged. The build now finds that the
clean head differs from the candidate head only by workflows its debug
commits add (``handoff.debug_workflows_only``) and takes the CI of the
candidate head.

For every record that waits in ``handoff.waiting_human`` on
``clean_head_ci_missing`` with a dispatch recorded as ``unsupported`` and no
CI evidence of the clean head, this migration returns it to
``handoff.preparing`` at the upstream branch step (the clean head, its
dispatch and its wait are cleared), bumps the revision and clears the
pending action, so the controller builds the upstream branch again. The
build is idempotent: the reviewed series rebuilds to the same clean head and
nothing is written. The migration job runs this file once and removes it in
the commit that publishes what it wrote (``migrate``).
"""
from __future__ import annotations

from pathlib import Path

import engine
import lifecycle
import schemas
import state

MIGRATION = "rebuild-clean-head-of-debug-workflows"
KIND = "record_clean_head_rebuild_requested"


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
                or pending.get("kind") != "clean_head_ci_missing" \
                or not str(dispatch.get("reason") or "").startswith("unsupported:") \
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
