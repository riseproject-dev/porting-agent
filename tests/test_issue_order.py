# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Nothing of a tick depends on the order of the tracking issues: only
intake and the fork clash of a provisioning outcome read the records of the
other issues, and the reports are merged."""

from __future__ import annotations

import unittest

from pipeline import tick as tick_module
from pipeline.steps import decide as controller
from tests.helpers import OWNER, contribution, policy
from tests.test_processing_errors import A, B, T


class TestIssueOrder(unittest.TestCase):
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
