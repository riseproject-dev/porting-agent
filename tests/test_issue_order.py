# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""A tick processes one tracking issue after another: every step of the tick
runs for the contributions of one issue before the next issue, and only
intake and the fork clash of a provisioning outcome read the records of the
other issues."""

from __future__ import annotations

import contextlib
import unittest
from unittest import mock

from pipeline import isolation, reconcile
from pipeline.steps import decide as controller
from tests.helpers import OWNER, contribution, policy
from tests.test_processing_errors import A, B, T, other_waiting, tick, waiting


class TestIssueOrder(unittest.TestCase):
    def test_the_issues_of_a_contribution_come_first_by_number(self):
        records = {"b": other_waiting(), "a": waiting()}
        order = reconcile.issue_order(
            records, issues=[{"number": 40}, {"number": 12}],
            comments=[{"issue_number": 30}, {"issue_number": 13}])
        self.assertEqual(order, [(12, ["a"]), (13, ["b"]), (30, []), (40, [])])

    def test_every_step_runs_for_one_issue_before_the_next(self):
        steps: list[tuple[str, str]] = []
        real = isolation.contribution

        @contextlib.contextmanager
        def recorded(cid, step):
            steps.append((cid, step))
            with real(cid, step):
                yield

        with mock.patch("pipeline.isolation.contribution", recorded):
            output = tick([other_waiting(), waiting()])
        self.assertEqual(output.failures, [])
        cids = [cid for cid, _step in steps]
        self.assertEqual(sorted(set(cids)), [A, B])
        # Every step of issue 12 (A) runs before the first step of issue 13 (B).
        self.assertEqual(cids, sorted(cids, key=[A, B].index))
        self.assertGreater(len({step for cid, step in steps if cid == A}), 1)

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
            reconcile.merge_report(into, {
                "controller": {"alerts": [dict(fact), {"contribution": cid, "alert": "x"}],
                               "at": "now"},
                "observation": [{"contribution": cid}]})
        self.assertEqual(into["controller"]["alerts"],
                         [fact, {"contribution": A, "alert": "x"},
                          {"contribution": B, "alert": "x"}])
        self.assertEqual(into["observation"], [{"contribution": A}, {"contribution": B}])


if __name__ == "__main__":
    unittest.main()
