# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The one-shot migration ``migrations/drop_superseded_series_requirements.py``:
the series requirements evidence of a replaced plan leaves the pending
feedback, and a record that waits on a worker question about it returns to
the CI wait."""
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
migration = migrate.load(ROOT, "migrations/drop_superseded_series_requirements.py")
OPEN = policy(read_only=False)
BEFORE = "2026-11-17T12:00:00+00:00"
STALE = "series-requirements-2-aaaaaaaaaaaa"
LATER = "2026-11-19T12:00:00+00:00"


def evidence(evidence_id, kind, at):
    return {"schema_version": 1, "evidence_id": evidence_id,
            "contribution_id": "example--proj/12", "kind": kind, "policy_version": "test",
            "collected_at": at, "summary": "s", "limitations": [], "data": {}, "digests": {}}


def waiting(question, **over):
    return contribution(
        activity="waiting_human", pending_feedback_evidence_ids=[STALE],
        pending_human_action={"kind": "answer_question", "requested_at": NOW,
                              "reminded_at": None, "escalated_at": None, "counter": None},
        **over), {"schema_version": 1, "contribution_id": "example--proj/12", "sequence": 1,
                  "at": NOW, "kind": "require_clarification", "from": {}, "to": {},
                  "cause": {"type": "result", "id": "1"}, "revision_bumped": False,
                  "details": {"question": question}}


class TestDropSupersededSeriesRequirements(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, record, event, *, measured=BEFORE, extra=()):
        files = {state.record_path("contributions", record): record,
                 ".state/events/example--proj--12/00000001.json": event,
                 ".state/evidence/plan-1.json": evidence("plan-1", "plan", NOW),
                 f".state/evidence/{STALE}.json": evidence(STALE, "series_requirements", measured)}
        for item in extra:
            files[f".state/evidence/{item['evidence_id']}.json"] = item
        for rel, value in files.items():
            path = self.root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(canonical_json(value), encoding="utf-8")
        return state.record_path("contributions", record)

    def read(self, rel):
        return json.loads((self.root / rel).read_text(encoding="utf-8"))

    def test_a_question_about_the_superseded_evidence_returns_to_the_ci_wait(self):
        record, event = waiting(f"the task still carries {STALE}")
        path = self.write(record, event)
        written = migration.migrate(self.root, OPEN, now=LATER)
        self.assertEqual(written, [path, ".state/events/example--proj--12/00000002.json"])
        new = self.read(path)
        self.assertEqual(engine.state_key(new), "development.waiting_ci")
        self.assertEqual(new["pending_feedback_evidence_ids"], [])
        self.assertIsNone(new["pending_human_action"])
        self.assertEqual(new["revision"], record["revision"])
        recorded = self.read(written[1])
        self.assertEqual((recorded["kind"], recorded["cause"]["type"]),
                         (migration.KIND, "migration"))
        self.assertEqual(recorded["details"]["superseded_series_requirements"], [STALE])
        # Nothing is left to rewrite.
        self.assertEqual(migration.migrate(self.root, OPEN, now=LATER), [])

    def test_another_question_keeps_its_wait_and_loses_the_evidence(self):
        record, event = waiting("which Python versions?")
        path = self.write(record, event)
        migration.migrate(self.root, OPEN, now=LATER)
        new = self.read(path)
        self.assertEqual(engine.state_key(new), "development.waiting_human")
        self.assertEqual(new["pending_feedback_evidence_ids"], [])
        self.assertEqual(new["pending_human_action"]["kind"], "answer_question")

    def test_other_pending_feedback_keeps_the_wait(self):
        record, event = waiting(f"about {STALE}")
        record["pending_feedback_evidence_ids"] = ["review-1", STALE]
        path = self.write(record, event,
                          extra=[evidence("review-1", "human_relay", BEFORE)])
        migration.migrate(self.root, OPEN, now=LATER)
        new = self.read(path)
        self.assertEqual(engine.state_key(new), "development.waiting_human")
        self.assertEqual(new["pending_feedback_evidence_ids"], ["review-1"])

    def test_evidence_measured_against_the_recorded_plan_is_kept(self):
        record, event = waiting(f"about {STALE}")
        self.write(record, event, measured=LATER)
        self.assertEqual(migration.migrate(self.root, OPEN, now=LATER), [])


if __name__ == "__main__":
    unittest.main()
