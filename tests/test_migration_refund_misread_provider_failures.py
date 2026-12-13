# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The one-shot migration ``migrations/refund_misread_provider_failures.py``:
the charges of the runs whose provider failure the controller misread are
refunded, and a wait they exhausted takes the resume of that wait."""
import json
import tempfile
import unittest
from pathlib import Path

import engine
import migrate
import state
from common import canonical_json
from tests.helpers import NOW, contribution, policy

ROOT = Path(__file__).resolve().parents[1]
migration = migrate.load(ROOT, "migrations/refund_misread_provider_failures.py")
OPEN = policy(read_only=False)
LATER = "2026-11-19T12:00:00+00:00"
RUNS = ["48186000019", "48187581075", "48189315843"]


def event(seq, kind, run=None, charged=()):
    details = {"charged": list(charged)}
    if run:
        details["worker_run"] = run
    return {"schema_version": 1, "contribution_id": "example--proj/12", "sequence": seq,
            "at": NOW, "kind": kind, "from": {}, "to": {},
            "cause": {"type": "tick", "id": None}, "revision_bumped": False, "details": details}


def waiting(**over):
    rec = contribution(
        phase="upstream_review", activity="waiting_human", revision=9,
        pending_feedback_evidence_ids=["review-1"],
        upstream_pr={"base_ref": "main", "head_ref": "riscv64", "head_repository_id": 2,
                     "head_sha": "a" * 40, "id": 7, "number": 198,
                     "registered_by": {"id": 1, "login": "someone"},
                     "url": "https://github.com/example/proj/pull/198"},
        pending_human_action={"kind": "task_failed", "requested_at": NOW, "reminded_at": None,
                              "escalated_at": None, "counter": "failed_tasks"}, **over)
    rec["budget"] = dict(rec["budget"], failed_tasks=3, attempts_used=5)
    return rec


class TestRefundMisreadProviderFailures(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, record, events):
        files = {state.record_path("contributions", record): record}
        for item in events:
            files[f".state/events/example--proj--12/{item['sequence']:08d}.json"] = item
        for rel, value in files.items():
            path = self.root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(canonical_json(value), encoding="utf-8")
        return state.record_path("contributions", record)

    def read(self, rel):
        return json.loads((self.root / rel).read_text(encoding="utf-8"))

    def history(self, *tail):
        return [event(1, "request_review_revision", charged=["task_total"]),
                event(2, "allocate_task_retry", RUNS[0], ["failed_tasks", "task_total"]),
                event(3, "allocate_task_retry", RUNS[1], ["failed_tasks", "task_total"]),
                event(4, "exhaust_failed_tasks", RUNS[2], ["failed_tasks"]), *tail]

    def test_an_exhausted_revision_wait_returns_to_the_revision_state(self):
        record = waiting()
        path = self.write(record, self.history(event(5, "record_reminder")))
        written = migration.migrate(self.root, OPEN, now=LATER)
        self.assertEqual(written, [path, ".state/events/example--proj--12/00000006.json"])
        new = self.read(path)
        self.assertEqual(engine.state_key(new), "upstream_review.fix_needed")
        self.assertIsNone(new["pending_human_action"])
        self.assertEqual(new["revision"], 10)
        self.assertEqual((new["budget"]["failed_tasks"], new["budget"]["attempts_used"]), (0, 3))
        self.assertEqual(new["pending_feedback_evidence_ids"], ["review-1"])
        recorded = self.read(written[1])
        self.assertEqual((recorded["kind"], recorded["cause"]["type"]), (migration.KIND, "migration"))
        self.assertEqual(recorded["details"]["refunded"], {"failed_tasks": 3, "task_total": 2})

    def test_a_wait_that_moved_on_since_keeps_its_state(self):
        record = waiting()
        path = self.write(record, self.history(event(5, "record_actionable_review")))
        migration.migrate(self.root, OPEN, now=LATER)
        new = self.read(path)
        self.assertEqual(engine.state_key(new), "upstream_review.waiting_human")
        self.assertEqual(new["budget"]["failed_tasks"], 0)

    def test_an_exhausted_handoff_wait_returns_to_preparing(self):
        record = contribution(
            phase="handoff", activity="waiting_human", revision=32, clean_head_sha=None,
            handoff_request={"command_id": "observation-ci-1", "head": "a" * 40, "revision": 27},
            pending_human_action={"kind": "task_failed", "requested_at": NOW, "reminded_at": None,
                                  "escalated_at": None, "counter": "failed_tasks"})
        record["budget"] = dict(record["budget"], failed_tasks=3, attempts_used=19)
        runs = ["47204421578", "47239632200", "47243999567"]
        path = self.write(record, [
            event(1, "allocate_task_retry", runs[0], ["failed_tasks", "task_total"]),
            event(2, "allocate_task_retry", runs[1], ["failed_tasks", "task_total"]),
            event(3, "exhaust_failed_tasks", runs[2], ["failed_tasks"]),
            event(4, "record_reminder")])
        migration.migrate(self.root, OPEN, now=LATER)
        new = self.read(path)
        self.assertEqual(engine.state_key(new), "handoff.preparing")
        self.assertEqual((new["revision"], new["budget"]["failed_tasks"],
                          new["budget"]["attempts_used"]), (33, 0, 17))
        self.assertIsNone(new["pending_human_action"])
        self.assertIsNone(new["clean_head_ci_since"])

    def test_a_record_without_those_runs_is_not_written(self):
        record = waiting()
        self.write(record, [event(1, "allocate_task_retry", "1", ["failed_tasks"])])
        self.assertEqual(migration.migrate(self.root, OPEN, now=LATER), [])


if __name__ == "__main__":
    unittest.main()
