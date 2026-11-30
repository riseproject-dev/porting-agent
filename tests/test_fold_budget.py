# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Several Results in one tick: the folds share the state commit, so a tick
folds the Results that fit and reads the others again in the next one."""

from __future__ import annotations

import copy
import unittest
from datetime import datetime, timezone
from unittest import mock

import capacity
import controller
import reconcile
import tasks
from common import canonical_json
from tests.helpers import contribution, policy, result_missing
from tests.test_plan_gate import plan

T = datetime(2026, 11, 20, 12, tzinfo=timezone.utc)
NOW = T.isoformat()


def planning(n: int) -> tuple[dict, dict]:
    """A record waiting for its plan, and the Result of its planner run."""
    cid = f"example--proj{n}/12"
    rec = contribution(phase="planning", activity="agent_running", contribution_id=cid)
    key = f"{cid}@g0.r0:planning"
    rec["active_task"] = {"dedupe_key": key, "task": "planning", "revision": 0,
                          "requested_at": NOW, "deadline_at": NOW, "generation": 0, "attempt": 1,
                          "dispatched_run_id": None, "reason_ids": [], "feedback_evidence_ids": []}
    research = plan()
    research["contribution_id"] = cid
    pub = {"status": "planning", "task": {"contribution_id": cid, "revision": 0,
                                           "generation": 0, "dedupe_key": key},
           "worker_run_id": str(100 + n), "publication_artifact_id": 10 + n,
           "plan": research, "proposal": {"diagnosis": "Bounded wheel integration work."},
           "artifact": {"digest": "sha256:" + str(n) * 64}}
    return rec, pub


def tick(records: dict, pubs: list[dict], *, limit: int | None = None, queue=None, results=None):
    pol = policy(read_only=False)
    if limit is not None:
        pol["storage"] = dict(pol["storage"], max_commit_bytes=limit)
    snap = reconcile.Snapshot(contributions=records, operations={}, consumed={}, projects={},
                              evidence={})
    with mock.patch.object(reconcile, "HISTORY_BYTES_PER_TICK", 0), \
            mock.patch.object(reconcile, "FOLD_MARGIN_BYTES", 0):
        return reconcile.tick(None, snap, policy=pol, now=T, publications=pubs,
                              pressure=capacity.Pressure(ok=True), observe=False,
                              queue_works=queue, work_results=results,
                              dispatcher_runs=None if queue is None else [])


def committed(out) -> dict[str, dict]:
    return {r["contribution_id"]: r for k, r in out.staged if k == "contributions"}


class TestFoldBudget(unittest.TestCase):
    def setUp(self):
        self.pairs = [planning(n) for n in (1, 2, 3)]
        self.records = {f"c{i + 1}": rec for i, (rec, _pub) in enumerate(self.pairs)}
        self.pubs = [pub for _rec, pub in self.pairs]
        # What folding one plan takes in the commit.
        one = tick({"c1": copy.deepcopy(self.records["c1"])}, [self.pubs[0]])
        self.one = sum(len(canonical_json(r).encode()) for _k, r in one.staged)
        self.assertGreater(self.one, 10_000)

    def test_without_the_budget_every_result_is_folded(self):
        out = tick(copy.deepcopy(self.records), self.pubs)
        self.assertEqual(len([p for p in out.report["publications"] if "deferred" in p]), 0)
        self.assertEqual(len(committed(out)), 3)

    def test_three_large_plans_in_one_tick_fold_two_and_defer_one(self):
        limit = int(self.one * 2.6)
        out = tick(copy.deepcopy(self.records), self.pubs, limit=limit)
        deferred = [p for p in out.report["publications"] if "deferred" in p]
        self.assertEqual(len(deferred), 1)
        self.assertIn("state commit of this tick", deferred[0]["deferred"])
        folded = {cid: r for cid, r in committed(out).items() if r["phase"] != "planning"}
        self.assertEqual(len(folded), 2)
        self.assertLessEqual(sum(len(canonical_json(r).encode()) for _k, r in out.staged), limit)
        # The deferred artifact is read again: no record holds its id.
        waiting = [r for cid, r in committed(out).items() if r["phase"] == "planning"]
        for record in waiting:
            self.assertEqual(record.get("processed_publications") or [], [])

    def test_the_deferred_result_is_folded_by_the_next_tick(self):
        limit = int(self.one * 2.6)
        records = copy.deepcopy(self.records)
        out = tick(records, self.pubs, limit=limit)
        after = {r["contribution_id"]: r for r in records.values()}
        after.update(committed(out))
        waiting = [r for r in after.values() if r["phase"] == "planning"]
        self.assertEqual(len(waiting), 1)
        again = tick({f"c{i}": r for i, r in enumerate(after.values())}, self.pubs, limit=limit)
        done = committed(again)
        self.assertEqual(done[waiting[0]["contribution_id"]]["phase"], "provisioning")
        self.assertEqual([p for p in again.report["publications"] if "deferred" in p], [])

    def test_a_single_result_over_the_budget_is_still_folded(self):
        out = tick(copy.deepcopy({"c1": self.records["c1"]}), [self.pubs[0]], limit=1)
        self.assertEqual(committed(out)["example--proj1/12"]["phase"], "provisioning")

    def test_a_deferred_result_charges_nothing_in_dispatch_recovery(self):
        limit = int(self.one * 2.6)
        graphs = [tasks.graph_id(r["active_task"]["dedupe_key"]) for r in self.records.values()]
        queue = {graph: "completed" for graph in graphs}
        results = result_missing(*graphs)
        # With no Result collected, each task is terminal without one and the
        # table decides it: the control of what a deferred task is spared.
        control = tick(copy.deepcopy(self.records), [], queue=queue, results=results)
        self.assertEqual(len([r for k, r in control.staged if k == "events"]), 3)
        out = tick(copy.deepcopy(self.records), self.pubs, limit=limit, queue=queue,
                   results=results)
        deferred = [p["contribution"] for p in out.report["publications"] if "deferred" in p]
        self.assertEqual(len(deferred), 1)
        events = [r for k, r in out.staged if k == "events"
                  and r["contribution_id"] == deferred[0]]
        self.assertEqual(events, [])
        self.assertEqual(out.report["requested_effects"], [])


class TestSameTickCapacity(unittest.TestCase):
    def test_write_tasks_admitted_in_one_tick_share_the_headroom(self):
        records = {}
        for n in (1, 2):
            rec = contribution(contribution_id=f"example--proj{n}/12", activity="fix_needed",
                               last_ci_evidence_id=None)
            records[f"c{n}"] = rec
        pol = policy(read_only=False)
        pol["concurrency"] = dict(pol["concurrency"], coding_workers=4)
        # Headroom for one job: 99 pending of 100, none reserved.
        pressure = capacity.Pressure(ok=True, pending=0,
                                     per_entity={capacity.RISE_ENTITY: {"pending": 99}})
        res = controller.tick(contributions=records, operations={}, consumed={}, projects={},
                              policy=pol, inputs=controller.Inputs(now=T, pressure=pressure))
        self.assertEqual(len(res.requested_effects), 1)
        self.assertEqual(len(res.report["selected"]), 1)
        deferred = [d for d in res.report["deferred"] if "pending" in d["why"]]
        self.assertEqual(len(deferred), 1)
        # With headroom for both, both are admitted.
        roomy = capacity.Pressure(ok=True, per_entity={capacity.RISE_ENTITY: {"pending": 98}})
        res = controller.tick(contributions=copy.deepcopy(records), operations={}, consumed={},
                              projects={}, policy=pol,
                              inputs=controller.Inputs(now=T, pressure=roomy))
        self.assertEqual(len(res.requested_effects), 2)


if __name__ == "__main__":
    unittest.main()
