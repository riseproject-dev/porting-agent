# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Records written while patches and submission rewrites were reviewed by
a separate task: the record migration moves them out of the removed states and
drops the retired fields, instead of refusing the whole store."""

import json
import tempfile
import unittest
from pathlib import Path

import engine
import lifecycle
import state
from common import canonical_json
from tests.helpers import policy

LIVE = Path(__file__).parent / "fixtures" / "live-gate-dev" / "contribution.json"
NOW = "2026-11-23T09:00:00+00:00"
WORK = {"dedupe_key": "closeio--ciso8601/1@g0.r7:submission_review", "task": "submission_review",
        "generation": 0, "revision": 7, "attempt": 1, "requested_at": NOW, "deadline_at": NOW,
        "launched_at": None, "reason_ids": [], "feedback_evidence_ids": []}


def live():
    """The live record under the current names (the file is as committed
    before the task rename)."""
    return state.migrate_names("contributions", json.loads(LIVE.read_text()))[0]


def old_handoff(activity, **over):
    record = state.migrate_record_fields(live(), now=NOW)[0]
    record.update(activity=activity, pending_human_action=None, submission_review_id="review-1",
                  submission_rewrite_id="rewrite-1", **over)
    return record


class TestRetiredStates(unittest.TestCase):
    def migrate(self, record):
        self.assertTrue(state.needs_field_migration(record))
        new, event = state.migrate_record_fields(record, now=NOW)
        self.assertIsNone(engine.state_problem(new))
        self.assertFalse(state.needs_field_migration(new))
        return new, event

    def test_the_handoff_reviews_go_back_to_the_rewrite(self):
        for activity in ("review_pending", "reviewing"):
            with self.subTest(activity=activity):
                work = dict(WORK) if activity == "reviewing" else None
                new, event = self.migrate(old_handoff(activity, active_task=work))
                # The rewrite is due again, with no task requested.
                self.assertEqual((engine.state_key(new), lifecycle.submission_step(new)),
                                 ("handoff.preparing", lifecycle.STEP_REWRITE))
                self.assertEqual((new["active_task"], new["submission_rewrite_id"]), (None, None))
                self.assertNotIn("submission_review_id", new)
                self.assertEqual((event["details"]["from_state"], event["details"]["to_state"]),
                                 (f"handoff.{activity}", "handoff.preparing"))
                self.assertIn("submission_review_id", event["details"]["removed"])

    def test_a_later_handoff_record_only_drops_the_review_id(self):
        """`submission_review_id` stays set from the accepted review until the
        handoff ends: such a record must not stop the store."""
        steps = {lifecycle.STEP_UPSTREAM_BRANCH: {},
                 lifecycle.STEP_TESTS: {"clean_head_sha": "b" * 40, "clean_head_ci_since": NOW}}
        for step, fields in steps.items():
            with self.subTest(step=step):
                new, event = self.migrate(old_handoff("preparing", **fields))
                self.assertEqual((engine.state_key(new), lifecycle.submission_step(new)),
                                 ("handoff.preparing", step))
                self.assertEqual(new["submission_rewrite_id"], "rewrite-1")
                self.assertEqual(event["details"]["removed"], ["submission_review_id"])

    def test_held_patch_and_review_comments_are_dropped_whatever_they_hold(self):
        record = state.migrate_record_fields(live(), now=NOW)[0]
        record.update(held_patch={"candidate": "c" * 40}, review_comments=[{"id": 1}])
        new, event = self.migrate(record)
        self.assertNotIn("held_patch", new)
        self.assertNotIn("review_comments", new)
        self.assertEqual(sorted(event["details"]["removed"]), ["held_patch", "review_comments"])

    def test_the_development_reviews_go_back_to_a_patch(self):
        for activity in ("review_pending", "reviewing", "publishing"):
            with self.subTest(activity=activity):
                record = state.migrate_record_fields(live(), now=NOW)[0]
                record.update(phase="development", activity=activity, handoff_approval=None,
                              pending_human_action=None, clean_head_sha=None,
                              held_patch={"candidate": "c" * 40}, submission_rewrite_id=None,
                              active_task=dict(WORK, task="patch_review") if activity == "reviewing"
                              else None)
                new, event = self.migrate(record)
                self.assertEqual(engine.state_key(new), "development.fix_needed")
                self.assertEqual(new["active_task"], None)
                self.assertNotIn("held_patch", new)
                self.assertEqual(event["details"]["from_state"], f"development.{activity}")

    def test_a_publishing_record_with_its_held_result_is_requested_again(self):
        """Every old `development.publishing` entry held the Result of its
        publication: it is dropped with the patch, or nothing would ever run
        in `development.fix_needed` for it."""
        from datetime import datetime

        import capacity
        import reconcile

        record = state.migrate_record_fields(live(), now=NOW)[0]
        record.update(phase="development", activity="publishing", handoff_approval=None,
                      pending_human_action=None, clean_head_sha=None, submission_rewrite_id=None,
                      held_patch={"candidate": "c" * 40}, active_task=None,
                      pending_publication={"worker_run_id": "777", "attempts": 1,
                                           "last_reason": "infra", "next_attempt_at": NOW})
        new, event = self.migrate(record)
        self.assertEqual(engine.state_key(new), "development.fix_needed")
        self.assertIn("pending_publication", event["details"]["removed"])
        fixtures = Path(__file__).parent / "fixtures" / "live-handoff-r6"
        evidence = {item["evidence_id"]: item for item in (
            json.loads((fixtures / name).read_text()) for name in ("evidence-ci.json", "plan.json"))}
        snap = reconcile.Snapshot(contributions={"c": new}, consumed={},
                                  projects={}, evidence=evidence)
        out = reconcile.tick(None, snap, policy=policy(),
                             now=datetime.fromisoformat("2026-11-23T10:00:00+00:00"),
                             publications=[], pressure=capacity.Pressure(ok=True), observe=False)
        kinds = [e["kind"] for k, e in out.staged if k == "events"]
        self.assertIn("request_patch", kinds)

    def test_a_held_publication_is_drained_by_the_field_migration(self):
        """A Result held for a publish-only retry, which no longer exists, is
        dropped, and the record returns to the state that requests a task
        again; the retired fields go, and the replay fence keeps its ids
        under its new name."""
        record = state.migrate_record_fields(live(), now=NOW)[0]
        record.update(phase="development", activity="agent_running", handoff_approval=None,
                      pending_human_action=None, clean_head_sha=None,
                      submission_rewrite_id=None, active_task=None,
                      pending_publication={"worker_run_id": "777", "attempts": 1,
                                           "last_reason": "infra", "next_attempt_at": NOW},
                      proposal_artifact={"artifact_id": 5}, publication_operation_id="op-1")
        record["processed_publications"] = record.pop("processed_results")
        new, event = self.migrate(record)
        self.assertEqual(engine.state_key(new), "development.fix_needed")
        for name in ("pending_publication", "proposal_artifact", "publication_operation_id",
                     "processed_publications"):
            self.assertNotIn(name, new)
            self.assertIn(name, event["details"]["removed"])
        self.assertEqual(new["processed_results"], record["processed_publications"])
        self.assertIsNone(engine.state_problem(new))
        # The wait an exhausted publication caused is a failed task now.
        waiting = dict(record, activity="waiting_human", pending_publication=None,
                       pending_human_action={"kind": "publication_infrastructure_failure",
                                             "requested_at": NOW, "reminded_at": None,
                                             "escalated_at": None, "counter": "publish_recovery"})
        new, _event = self.migrate(waiting)
        self.assertEqual((engine.state_key(new), new["pending_human_action"]["kind"]),
                         ("development.waiting_human", "task_failed"))

    def test_a_review_that_could_not_run_becomes_a_failed_task(self):
        record = state.migrate_record_fields(live(), now=NOW)[0]
        record.update(phase="development", activity="waiting_human", handoff_approval=None,
                      clean_head_sha=None, submission_rewrite_id=None,
                      held_patch={"candidate": "c" * 40},
                      pending_human_action={"kind": "patch_review_unavailable", "requested_at": NOW,
                                            "reminded_at": None, "escalated_at": None,
                                            "counter": "task_recovery"})
        new, event = self.migrate(record)
        self.assertEqual(new["pending_human_action"]["kind"], "task_failed")
        self.assertIn("pending_human_action.kind patch_review_unavailable",
                      event["details"]["removed"])

    def test_the_store_is_migrated_not_refused(self):
        record = state.migrate_record_fields(live(), now=NOW)[0]
        record.update(phase="development", activity="reviewing", handoff_approval=None,
                      clean_head_sha=None, submission_rewrite_id=None,
                      held_patch={"candidate": "c" * 40}, active_task=dict(WORK))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".state/contributions/closeio--ciso8601--1.json"
            path.parent.mkdir(parents=True)
            path.write_text(canonical_json(record))
            pending = state.pending_record_migrations(Path(tmp), policy())
        self.assertEqual(pending, [".state/contributions/closeio--ciso8601--1.json"])


if __name__ == "__main__":
    unittest.main()
