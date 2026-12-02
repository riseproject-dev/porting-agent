# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Recover the exact Docker-blocked worker proposal into a bounded fresh task."""

import copy
import json
import shutil
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

import capacity
import reconcile
import worker_recovery
from tests.helpers import contribution, policy

ROOT = Path(__file__).parents[1]
FIXTURE = ROOT / "tests/fixtures/worker-docker-blocked"
RUN_ID = "44982902579"
ARTIFACT_ID = 14738278252


class TestWorkerBlockedRecovery(unittest.TestCase):
    def publication(self, temporary):
        directory = Path(temporary) / RUN_ID
        shutil.copytree(FIXTURE, directory)
        outcome = worker_recovery.normalize(directory, RUN_ID)
        (directory / "artifact-id").write_text(str(ARTIFACT_ID))
        publications = reconcile._publication_outcomes(Path(temporary))
        self.assertEqual(outcome["status"], "worker_blocked")
        return publications[0]

    def state(self):
        record = json.loads(
            (FIXTURE / "contribution.json").read_text()
        )
        record = copy.deepcopy(record)
        record.update(
            phase="development",
            activity="waiting_ci",
            active_task=None,
            active_operation_id=None,
            fork={
                "repository_id": 55,
                "name": "riseproject-upstreaming/ciso8601",
                "head_ref": "riscv64-dev",                 "head_sha": record["upstream"]["base_sha"],
                "pr_number": None,
            },
        )
        operations = {
            "op-e6b6689f44d1434a6adcabcd": json.loads(
                (FIXTURE / "canary-operation.json").read_text()
            ),
            "op-eedfbd35ac6db9c814795d66": json.loads(
                (FIXTURE / "fork-operation.json").read_text()
            ),
        }
        fork_op = operations["op-eedfbd35ac6db9c814795d66"]
        operations[fork_op["operation_id"]] = dict(fork_op, status="confirmed")
        project = json.loads((FIXTURE / "project.json").read_text())
        return record, operations, project

    def test_a_blocker_without_requested_task_is_a_late_result(self):
        """The record names the blocked run as its proposal, but holds no task
        for it and is at a later revision: the Result matches nothing and
        takes `record_late_effect`, once."""
        with tempfile.TemporaryDirectory() as temporary:
            publication = self.publication(temporary)
        record, operations, project = self.state()
        record["revision"] += 1
        # `development.waiting_ci` requires the development PR: a record
        # without one is healed first (``reconcile._heal_invariant``).
        record["fork"] = dict(record["fork"], pr_number=12)

        def tick(record, now):
            return reconcile.tick(
                None,
                reconcile.Snapshot(
                    {"c": record}, operations, {}, {project["project_id"]: project}, {}
                ),
                policy=policy(read_only=False),
                now=datetime.fromisoformat(now),
                publications=[publication],
                pressure=capacity.Pressure(ok=True),
                issues=[],
                comments=[],
                observe=False,
            )

        # Its artifact was received before: nothing is folded or recorded again.
        self.assertIn(ARTIFACT_ID, record["processed_results"])
        output = tick(record, "2026-11-22T05:30:00+00:00")
        self.assertFalse(any(kind in ("evidence", "events") for kind, _item in output.staged))
        # A first receipt of the same Result is recorded as late, once.
        fresh = dict(record, processed_results=[
            pid for pid in record["processed_results"] if pid != ARTIFACT_ID])
        output = tick(fresh, "2026-11-22T05:31:00+00:00")
        # The attempt is recorded for the history of the later tasks.
        self.assertEqual([item["kind"] for kind, item in output.staged if kind == "evidence"],
                         ["worker_report"])
        self.assertEqual([item["kind"] for kind, item in output.staged if kind == "events"],
                         ["record_late_effect"])
        final = [item for kind, item in output.staged if kind == "contributions"][-1]
        self.assertEqual((final["revision"], final["budget"]), (fresh["revision"], fresh["budget"]))
        repeated = tick(final, "2026-11-22T05:32:00+00:00")
        self.assertFalse(any(kind == "events" for kind, _item in repeated.staged))

    def test_blocked_outcomes_charge_no_progress_and_its_exhaustion_waits_for_a_human(self):
        import controller

        record = contribution(phase="development", activity="agent_running")
        proposal = json.loads((FIXTURE / "proposal.json").read_text())
        before = copy.deepcopy(record["budget"])
        for attempt in (1, 2):
            outcome = {
                "status": "worker_blocked",
                "failure_class": "infrastructure",
                "reason": "Docker unavailable",
                "proposal": proposal,
                "artifact": {
                    "digest": "sha256:" + str(attempt) * 64,
                    "run_id": str(100 + attempt),
                },
            }
            # Each blocked Result answers a task requested in agent_running.
            record = dict(record, activity="agent_running",
                          active_task={"dedupe_key": f"example--proj/12@g0.r{record['revision']}"
                                                     ":development_patch",
                                       "task": "development_patch",
                                       "revision": record["revision"], "attempt": 1,
                                       "requested_at": "2026-11-22T05:00:00+00:00",
                                       "deadline_at": "2026-11-22T23:00:00+00:00",
                                       "generation": 0, "launched_at": None,
                                       "reason_ids": [], "feedback_evidence_ids": []})
            record, _staged = reconcile.apply_publication(
                record,
                outcome,
                now=f"2026-11-22T05:3{attempt}:00+00:00",
                policy=policy(read_only=False),
                worker_run_id=str(100 + attempt),
            )
        # Each blocked outcome charges `no_progress` only; `task_total` and
        # the clusters are charged when a task is allocated.
        self.assertEqual(record["budget"]["no_progress_streak"],
                         before["no_progress_streak"] + 2)
        self.assertEqual(record["budget"]["attempts_used"], before["attempts_used"])
        self.assertEqual(record["budget"]["clusters"], before["clusters"])
        self.assertEqual((record["phase"], record["activity"]), ("development", "fix_needed"))

        def select(record):
            res = controller.tick(contributions={"c": record}, operations={}, consumed={},
                                  projects={}, policy=policy(),
                                  inputs=controller.Inputs(now=datetime.fromisoformat(
                                      "2026-11-22T06:00:00+00:00"),
                                      pressure=capacity.Pressure(ok=True)))
            return res, [item for kind, item in res.staged if kind == "contributions"][-1]

        # `no_progress` is exhausted where the next task is due: the
        # contribution waits for a human, and no planning runs again.
        res, waiting = select(record)
        self.assertEqual([e["kind"] for k, e in res.staged if k == "events"],
                         ["exhaust_repair_attempts"])
        self.assertEqual((waiting["phase"], waiting["activity"]),
                         ("development", "waiting_human"))
        self.assertEqual((waiting["pending_human_action"]["kind"],
                          waiting["pending_human_action"]["counter"]),
                         ("repair_budget_exhausted", "no_progress"))
        self.assertEqual(waiting["budget"]["no_progress_streak"],
                         record["budget"]["no_progress_streak"])
        self.assertIsNone(waiting["refresh"])
        self.assertIsNone(waiting["parked_reason"])
        self.assertIsNone(waiting["active_task"])

    def test_other_blocked_or_mutated_proposals_are_not_reclassified(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / RUN_ID
            shutil.copytree(FIXTURE, directory)
            proposal_path = directory / "proposal.json"
            proposal = json.loads(proposal_path.read_text())
            proposal["failure_cluster"] = "dependency-missing"
            proposal_path.write_text(json.dumps(proposal))
            outcome = worker_recovery.normalize(directory, RUN_ID)
        self.assertEqual(outcome["status"], "proposal")


if __name__ == "__main__":
    unittest.main()
