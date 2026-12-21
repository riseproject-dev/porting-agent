# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""A tick processes one tracking issue after another: every step of the tick
runs for the contributions of one issue before the next issue, and only
intake and the fork clash of a provisioning outcome read the records of the
other issues."""

from __future__ import annotations

import contextlib
import threading
import unittest
from unittest import mock

from pipeline import isolation
from pipeline import tick as tick_module
from pipeline.steps import decide as controller
from tests.helpers import OWNER, contribution, policy
from tests.test_processing_errors import A, B, T, comment, other_waiting, tick, waiting

# A pause on each tracking issue, so that the tick stages records for both.
PAUSES = [comment("/upstreaming pause", 13, 901), comment("/upstreaming pause", 12, 900)]


class TestIssueOrder(unittest.TestCase):
    def test_the_issues_of_a_contribution_come_first_by_number(self):
        records = {"b": other_waiting(), "a": waiting()}
        order = tick_module.issue_order(
            records, issues=[{"number": 40}, {"number": 12}],
            comments=[{"issue_number": 30}, {"issue_number": 13}])
        self.assertEqual(order, [(12, ["a"]), (13, ["b"]), (30, []), (40, [])])

    def test_every_step_of_an_issue_runs_in_one_thread(self):
        steps: list[tuple[str, str, int]] = []
        real = isolation.contribution

        @contextlib.contextmanager
        def recorded(cid, step):
            steps.append((cid, step, threading.get_ident()))
            with real(cid, step):
                yield

        with mock.patch("pipeline.isolation.contribution", recorded):
            output = tick([other_waiting(), waiting()], comments=PAUSES)
        self.assertEqual(output.failures, [])
        self.assertEqual(sorted({cid for cid, _step, _thread in steps}), [A, B])
        for cid in (A, B):
            self.assertGreater(len({step for c, step, _t in steps if c == cid}), 1)
            self.assertEqual(len({t for c, _step, t in steps if c == cid}), 1)
        # The staged records are merged in the order of the issues: 12 (A), 13 (B).
        # (``observe_ci.dedupe`` puts the records before the events.)
        for events in (False, True):
            staged = [r["contribution_id"] for kind, r in output.staged
                      if (kind == "events") == events]
            self.assertEqual(sorted(set(staged)), [A, B])
            self.assertEqual(staged, sorted(staged, key=[A, B].index))

    def test_one_thread_and_four_threads_stage_the_same(self):
        with mock.patch.object(tick_module, "ISSUE_THREADS", 1):
            one = tick([other_waiting(), waiting()], comments=PAUSES)
        four = tick([other_waiting(), waiting()], comments=PAUSES)
        self.assertTrue(one.staged)
        self.assertEqual(one.staged, four.staged)
        self.assertEqual(one.report["observation"], four.report["observation"])

    def test_intake_reads_a_parked_contribution_of_another_issue(self):
        from tests.test_commands_intake import issue

        parked = contribution(phase="parked", activity="idle")
        parked["upstream"] = dict(parked["upstream"], full_name="Example/Proj")
        res = controller.tick(
            contributions={}, consumed={}, policy=policy(), others=[parked],
            inputs=controller.Inputs(now=T, issues=[issue()], acceptances={77: OWNER["id"]}))
        self.assertEqual([d["decision"] for d in res.report["intake"]], ["parked"])
        # Nothing is decided for the records of the other issues.
        self.assertEqual(res.staged, [])

    def test_a_fact_of_the_tick_is_alerted_once(self):
        fact = {"alert": "the planner and worker runs could not be listed"}
        into = {"controller": {"alerts": [], "at": "now"}, "observation": []}
        for cid in (A, B):
            tick_module.merge_report(into, {
                "controller": {"alerts": [dict(fact), {"contribution": cid, "alert": "x"}],
                               "at": "now"},
                "observation": [{"contribution": cid}]})
        self.assertEqual(into["controller"]["alerts"],
                         [fact, {"contribution": A, "alert": "x"},
                          {"contribution": B, "alert": "x"}])
        self.assertEqual(into["observation"], [{"contribution": A}, {"contribution": B}])


if __name__ == "__main__":
    unittest.main()
