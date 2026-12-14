# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The one-shot migration ``migrations/refund_skipped_result_handover.py``:
the charges of the runs whose Result handover was skipped are refunded, and
a development wait they exhausted takes the resume of that wait."""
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
migration = migrate.load(ROOT, "migrations/refund_skipped_result_handover.py")
OPEN = policy(read_only=False)
LATER = "2026-11-19T12:00:00+00:00"
RUNS = ["49316805289", "49319443958", "49322206485"]


def event(seq, kind, run=None, charged=()):
    details = {"charged": list(charged)}
    if run:
        details["worker_run"] = run
    return {"schema_version": 1, "contribution_id": "example--proj/12", "sequence": seq,
            "at": NOW, "kind": kind, "from": {}, "to": {},
            "cause": {"type": "tick", "id": None}, "revision_bumped": False, "details": details}


def waiting(**over):
    rec = contribution(
        activity="waiting_human", revision=6,
        pending_human_action={"kind": "task_failed", "requested_at": NOW, "reminded_at": None,
                              "escalated_at": None, "counter": "failed_tasks"}, **over)
    rec["budget"] = dict(rec["budget"], failed_tasks=3, attempts_used=5)
    return rec


class TestRefundSkippedResultHandover(unittest.TestCase):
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
        return [event(1, "request_patch", charged=["task_total"]),
                event(2, "allocate_task_retry", RUNS[0], ["failed_tasks", "task_total"]),
                event(3, "allocate_task_retry", RUNS[1], ["failed_tasks", "task_total"]),
                event(4, "exhaust_failed_tasks", RUNS[2], ["failed_tasks"]), *tail]

    def test_an_exhausted_development_wait_returns_to_fix_needed(self):
        record = waiting()
        path = self.write(record, self.history(event(5, "record_reminder")))
        written = migration.migrate(self.root, OPEN, now=LATER)
        self.assertEqual(written, [path, ".state/events/example--proj--12/00000006.json"])
        new = self.read(path)
        self.assertEqual(engine.state_key(new), "development.fix_needed")
        self.assertIsNone(new["pending_human_action"])
        self.assertEqual(new["revision"], 7)
        self.assertEqual((new["budget"]["failed_tasks"], new["budget"]["attempts_used"]), (0, 3))
        recorded = self.read(written[1])
        self.assertEqual((recorded["kind"], recorded["cause"]["type"]), (migration.KIND, "migration"))
        self.assertEqual(recorded["details"]["refunded"], {"failed_tasks": 3, "task_total": 2})
        self.assertEqual(recorded["details"]["worker_runs"], sorted(RUNS))

    def test_a_wait_that_moved_on_since_keeps_its_state(self):
        record = waiting()
        path = self.write(record, self.history(event(5, "record_actionable_review")))
        migration.migrate(self.root, OPEN, now=LATER)
        new = self.read(path)
        self.assertEqual(engine.state_key(new), "development.waiting_human")
        self.assertEqual(new["budget"]["failed_tasks"], 0)

    def test_a_paused_wait_keeps_its_state(self):
        record = waiting(paused=True)
        path = self.write(record, self.history())
        migration.migrate(self.root, OPEN, now=LATER)
        self.assertEqual(engine.state_key(self.read(path)), "development.waiting_human")

    def test_a_record_without_those_runs_is_not_written(self):
        record = waiting()
        self.write(record, [event(1, "allocate_task_retry", "1", ["failed_tasks"])])
        self.assertEqual(migration.migrate(self.root, OPEN, now=LATER), [])


if __name__ == "__main__":
    unittest.main()
