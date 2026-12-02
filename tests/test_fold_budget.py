# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Several Results in one tick are all folded, whatever their size, and the
write tasks admitted in one tick share the runner headroom."""

from __future__ import annotations

import copy
import unittest
from datetime import datetime, timezone

import capacity
import controller
import reconcile
from tests.helpers import contribution, policy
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
                          "launched_at": None, "reason_ids": [], "feedback_evidence_ids": []}
    research = plan()
    research["contribution_id"] = cid
    pub = {"status": "planning", "task": {"contribution_id": cid, "revision": 0,
                                           "generation": 0, "dedupe_key": key},
           "worker_run_id": str(100 + n), "publication_artifact_id": 10 + n,
           "plan": research, "proposal": {"diagnosis": "Bounded wheel integration work."},
           "artifact": {"digest": "sha256:" + str(n) * 64}}
    return rec, pub


def tick(records: dict, pubs: list[dict]):
    snap = reconcile.Snapshot(contributions=records, operations={}, consumed={}, projects={},
                              evidence={})
    return reconcile.tick(None, snap, policy=policy(read_only=False), now=T, publications=pubs,
                          pressure=capacity.Pressure(ok=True), observe=False)


def committed(out) -> dict[str, dict]:
    return {r["contribution_id"]: r for k, r in out.staged if k == "contributions"}


class TestFolds(unittest.TestCase):
    def test_every_result_of_a_tick_is_folded_whatever_its_size(self):
        pairs = [planning(n) for n in (1, 2, 3)]
        for _rec, pub in pairs:
            pub["plan"]["upstream_history"] = [{"note": "x" * 800}] * 1500
        records = {f"c{n}": rec for n, (rec, _pub) in enumerate(pairs)}
        out = tick(records, [pub for _rec, pub in pairs])
        self.assertEqual(len(committed(out)), 3)
        self.assertFalse([p for p in out.report["publications"] if p.get("deferred")])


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
