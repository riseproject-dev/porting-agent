# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Planner and worker runs execute in parallel, limited by the queue and the
runners: the controller allocates every contribution that is due, one task
each, the dispatcher stages and launches them all in one run, and their
Results fold in the same tick."""

from __future__ import annotations

import copy
import unittest
from datetime import datetime, timezone
from pathlib import Path

import capacity
import controller
import queue_policy
import reconcile
import tasks
from common import load_policy
from tests.helpers import contribution, policy
from tests.test_plan_gate import plan

ROOT = Path(__file__).resolve().parents[1]
T = datetime(2026, 11, 20, 12, tzinfo=timezone.utc)


def due(n: int) -> dict:
    rec = contribution(phase="planning", activity="idle",
                       contribution_id=f"example--proj{n}/{10 + n}")
    rec["upstream"] = dict(rec["upstream"], repository_id=100 + n, base_ref="main",
                           base_sha=str(n) * 40)
    return rec


class TestParallelTasks(unittest.TestCase):
    def test_the_cap_on_tasks_in_flight_is_the_queues_open_claim_limit(self):
        """`coding_workers` is the number of open Claims the queue admits, so
        the controller never allocates what the queue would leave unclaimed,
        and the dispatcher can launch every task it stages."""
        pool = queue_policy.load_compiled()["pools"]["default"]
        workers = load_policy()["concurrency"]["coding_workers"]
        self.assertEqual(workers, pool["logical_limit"])
        self.assertEqual(workers, pool["native_limit"])
        self.assertLessEqual(workers, queue_policy.load_dispatch_budget())

    def test_two_contributions_due_together_get_tasks_one_dispatcher_run_and_both_fold(self):
        pol = policy(read_only=False)
        records = {f"c{n}": due(n) for n in (1, 2)}
        # A third contribution already holds a task: it gets nothing.
        busy = contribution(phase="development", activity="agent_running",
                            contribution_id="example--busy/9")
        busy["active_task"] = {"dedupe_key": "example--busy/9@g0.r1:development_patch",
                               "task": "development_patch", "revision": 1, "generation": 0,
                               "attempt": 1, "requested_at": T.isoformat(),
                               "deadline_at": T.isoformat(), "dispatched_run_id": None,
                               "reason_ids": [], "feedback_evidence_ids": []}
        records["busy"] = busy
        res = controller.tick(contributions=copy.deepcopy(records), operations={}, consumed={},
                              projects={}, policy=pol,
                              inputs=controller.Inputs(now=T, pressure=capacity.Pressure(ok=True)))
        # 1. Both due contributions get a task of their own; the busy one none.
        selected = sorted(item["contribution"] for item in res.report["selected"])
        self.assertEqual(selected, ["example--proj1/11", "example--proj2/12"])
        self.assertEqual(len(res.requested_effects), 2)
        self.assertEqual({e["type"] for e in res.requested_effects}, {"submit_task"})
        claimed = {r["contribution_id"]: r for k, r in res.staged if k == "contributions"}
        # 2. The dispatcher stages both and asks for one Claim and one run each.
        nodes = [tasks.node(tasks.request_from_active(claimed[cid]), claimed[cid],
                            control_repo_id="123", allowed_paths=[])
                 for cid in sorted(selected)]
        staged_plan = tasks.plan(nodes)
        self.assertEqual(len(staged_plan["nodes"]), 2)
        self.assertEqual(staged_plan["dispatch"],
                         {"pool": "default", "max_claims": 2, "max_dispatches": 2})
        self.assertEqual({n["worker_profile"] for n in nodes}, {"planner"})
        # ... and the controller launches that one dispatcher once for both.
        text = (ROOT / ".github/workflows/controller.yml").read_text()
        self.assertEqual(text.count("gh workflow run dispatcher.lock.yml"), 1)
        # 3. Both Results fold in one tick.
        pubs = []
        for n, cid in enumerate(sorted(selected), start=1):
            record = claimed[cid]
            research = plan()
            research["contribution_id"] = cid
            pubs.append({"status": "planning",
                         "task": {"contribution_id": cid, "revision": record["revision"],
                                  "generation": record["generation"],
                                  "dedupe_key": record["active_task"]["dedupe_key"]},
                         "worker_run_id": str(500 + n), "publication_artifact_id": 20 + n,
                         "plan": research, "proposal": {"diagnosis": "Bounded wheel work."},
                         "artifact": {"digest": "sha256:" + str(n) * 64}})
        snap = reconcile.Snapshot(contributions={f"c{i}": claimed[cid]
                                                 for i, cid in enumerate(sorted(selected))},
                                  operations={}, consumed={}, projects={}, evidence={})
        out = reconcile.tick(None, snap, policy=pol, now=T, publications=pubs,
                             pressure=capacity.Pressure(ok=True), observe=False)
        folded = {r["contribution_id"]: r for k, r in out.staged if k == "contributions"}
        self.assertEqual({cid: (r["phase"], r["active_task"]) for cid, r in folded.items()},
                         {cid: ("provisioning", None) for cid in selected})
        self.assertEqual([p for p in out.report["publications"] if "deferred" in p], [])


if __name__ == "__main__":
    unittest.main()
