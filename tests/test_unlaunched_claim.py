# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""A dispatcher run reserved the launch of a claimed task and failed before
starting it: GitHub refused the dispatch tag at the commit the run pinned,
since `main` had moved on with a workflow change. The Work stays claimed
with its dispatch reserved and no worker run, which the dispatch recovery
skipped as a live Claim, so nothing ever launched the dispatcher run that
releases the reservation."""

from __future__ import annotations

import copy
import json
import unittest
from datetime import datetime, timezone
from pathlib import Path

import queue_result
import reconcile
import tasks
from tests.helpers import policy

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "live-widget-gateway"
RECORD = json.loads((FIXTURE / "contribution.json").read_text())
GRAPH = tasks.graph_id(RECORD["active_task"]["dedupe_key"])
RESERVER = "46678114137"
NOW = datetime(2026, 12, 1, 15, 46, tzinfo=timezone.utc)


def projection(dispatch_state="reserved", claim_state="open", work_state="claimed"):
    return {
        "works": {"w": {"work_id": "w", "graph_id": GRAPH, "state": work_state}},
        "claims": {"c": {"work_id": "w", "dispatch_id": "d", "state": claim_state}},
        "dispatches": {"d": {"dispatch_id": "d", "request_id": "r", "state": dispatch_state}},
        "requests": {"r": {"actor": {"role": "dispatcher", "run_id": RESERVER}}},
    }


def run(run_id, created, status="completed", conclusion="failure"):
    return {"id": int(run_id), "status": status, "conclusion": conclusion,
            "created_at": created, "updated_at": created}


def recover(runs, unlaunched):
    return reconcile.dispatch_recovery(
        {"c": copy.deepcopy(RECORD)}, runs=runs, queue_works={GRAPH: "claimed"}, now=NOW,
        policy=policy(), unlaunched=unlaunched)


class TestUnlaunchedClaim(unittest.TestCase):
    def test_only_a_reserved_dispatch_of_an_open_claim_is_unlaunched(self):
        self.assertEqual(queue_result.unlaunched_claims(projection()), {GRAPH: RESERVER})
        self.assertEqual(queue_result.unlaunched_claims(projection(dispatch_state="bound")), {})
        self.assertEqual(queue_result.unlaunched_claims(projection(claim_state="cancelled")), {})
        self.assertEqual(queue_result.unlaunched_claims(projection(work_state="available")), {})
        self.assertEqual(queue_result.unlaunched_claims(None), {})

    def test_a_live_claim_without_a_reservation_is_left_to_its_worker(self):
        relaunch, staged, report = recover([run(RESERVER, "2026-12-01T15:21:33Z")], {})
        self.assertEqual((relaunch, staged, report), ([], [], []))

    def test_the_dispatcher_is_launched_free_once_the_reserving_run_ended(self):
        relaunch, staged, [entry] = recover([run(RESERVER, "2026-12-01T15:21:33Z")],
                                            {GRAPH: RESERVER})
        self.assertEqual(staged, [])
        self.assertEqual([r["type"] for r in relaunch], ["relaunch_dispatcher"])
        self.assertTrue(entry["decision"].startswith("relaunch: dispatcher run 46678114137"))
        self.assertNotIn("alert", entry)

    def test_a_dispatcher_in_flight_decides_nothing(self):
        relaunch, staged, [entry] = recover(
            [run(RESERVER, "2026-12-01T15:21:33Z"),
             run("46690000000", "2026-12-01T15:40:00Z", status="in_progress", conclusion=None)],
            {GRAPH: RESERVER})
        self.assertEqual((relaunch, staged), ([], []))
        self.assertTrue(entry["decision"].startswith("dispatcher running"))

    def test_a_reservation_that_outlives_a_later_dispatcher_run_is_held_and_alerted(self):
        relaunch, staged, [entry] = recover(
            [run(RESERVER, "2026-12-01T15:21:33Z"), run("46690000000", "2026-12-01T15:30:00Z")],
            {GRAPH: RESERVER})
        self.assertEqual((relaunch, staged), ([], []))
        self.assertTrue(entry["decision"].startswith("held: dispatcher run 46678114137"))
        self.assertIn("alert", entry)


if __name__ == "__main__":
    unittest.main()
