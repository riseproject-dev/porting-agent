# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Planner and worker runs execute in parallel, limited by the controller's cap
and the runners: the controller allocates every contribution that is due, one
task each, launches one run for each of them, and their Results fold in the
same tick."""

from __future__ import annotations

import copy
import unittest
from datetime import datetime, timezone
from pathlib import Path

import capacity
import controller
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
    def test_the_cap_on_runs_in_flight_is_the_policy(self):
        self.assertEqual(load_policy()["concurrency"]["coding_workers"], 16)

    def test_two_contributions_due_together_get_a_run_each_and_both_fold(self):
        pol = policy(read_only=False)
        records = {f"c{n}": due(n) for n in (1, 2)}
        # A third contribution already holds a task: it gets nothing.
        busy = contribution(phase="development", activity="agent_running",
                            contribution_id="example--busy/9")
        busy["active_task"] = {"dedupe_key": "example--busy/9@g0.r1:development_patch",
                               "task": "development_patch", "revision": 1, "generation": 0,
                               "attempt": 1, "requested_at": T.isoformat(),
                               "deadline_at": T.isoformat(), "launched_at": None,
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
        # 2. One planner run is launched for each of them.
        launches = [tasks.launch(tasks.request_from_active(claimed[cid]))
                    for cid in sorted(selected)]
        self.assertEqual({item["workflow"] for item in launches}, {"planner.lock.yml"})
        self.assertEqual(len({item["task_id"] for item in launches}), 2)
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
        # Each plan admits development on the fork its record names, and the
        # patch task of each is requested in the same tick.
        self.assertEqual({cid: (r["phase"], r["activity"], r["active_task"]["task"], r["fork"])
                          for cid, r in folded.items()},
                         {cid: ("development", "agent_running", "development_patch",
                                claimed[cid]["fork"]) for cid in selected})
        self.assertEqual(sorted(e["contribution_id"] for k, e in out.staged
                                if k == "events" and e["kind"] == "admit_development"),
                         sorted(selected))
        self.assertEqual([p for p in out.report["publications"] if "deferred" in p], [])


if __name__ == "__main__":
    unittest.main()
