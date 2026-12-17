# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The one-shot migration ``migrations/unfence_development_pr_questions.py``:
a question on the development PR that ``record_explanation`` fenced is
released from the processed ids, so the next tick reads it as feedback."""
import json
import tempfile
import unittest
from pathlib import Path

import engine
import migrate
import state
from common import canonical_json
from tests.helpers import NOW, SHA_A, contribution, policy

ROOT = Path(__file__).resolve().parents[1]
migration = migrate.load(ROOT, "migrations/unfence_development_pr_questions.py")
OPEN = policy(read_only=False)
LATER = "2026-11-19T12:00:00+00:00"
QUESTION = 4957506355
EVIDENCE = "inquiry-2-1-4957506355"


def gate(**over):
    rec = contribution(phase="handoff", activity="awaiting_submission",
                       pending_human_action={"kind": "submit_upstream", "requested_at": NOW,
                                             "reminded_at": None, "escalated_at": None,
                                             "counter": None},
                       **over)
    rec["processed_review_comment_ids"] = [17, QUESTION]
    return rec


def explanation(record, from_state="handoff.awaiting_submission"):
    return {"schema_version": 1, "contribution_id": record["contribution_id"], "sequence": 0,
            "at": NOW, "kind": "record_explanation", "from": {}, "to": {},
            "cause": {"type": "observation", "id": EVIDENCE}, "revision_bumped": False,
            "details": {"evidence_id": EVIDENCE, "from_state": from_state,
                        "to_state": from_state, "verb": "record_explanation"}}


def inquiry(record):
    return {"schema_version": 1, "evidence_id": EVIDENCE, "kind": "human_inquiry",
            "contribution_id": record["contribution_id"], "collected_at": NOW,
            "policy_version": "test", "digests": {"head": SHA_A}, "summary": "why?",
            "limitations": [],
            "data": {"comments": [{"id": QUESTION, "commit_id": SHA_A, "body": "why?"}],
                     "conversation_comments": []}}


class TestUnfenceDevelopmentPrQuestions(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, record, event):
        rel = state.record_path("contributions", record)
        evidence = f"{state.STATE_ROOT}/evidence/{EVIDENCE}.json"
        for path, data in ((rel, record), (state.record_path("events", event), event),
                           (evidence, inquiry(record))):
            (self.root / path).parent.mkdir(parents=True, exist_ok=True)
            (self.root / path).write_text(canonical_json(data), encoding="utf-8")
        return rel

    def read(self, rel):
        return json.loads((self.root / rel).read_text(encoding="utf-8"))

    def test_the_question_is_released_and_the_state_kept(self):
        record = gate()
        path = self.write(record, explanation(record))
        written = migration.migrate(self.root, OPEN, now=LATER)
        self.assertEqual(len(written), 2)
        new = self.read(path)
        self.assertEqual(new["processed_review_comment_ids"], [17])
        self.assertEqual(engine.state_key(new), "handoff.awaiting_submission")
        self.assertEqual(new["revision"], record["revision"])
        recorded = self.read(written[1])
        self.assertEqual((recorded["kind"], recorded["cause"]["type"], recorded["sequence"]),
                         (migration.KIND, "migration", 1))
        self.assertEqual(recorded["details"]["released"],
                         {"processed_review_comment_ids": [QUESTION]})

    def test_an_explanation_of_the_upstream_pr_is_not_written(self):
        record = gate()
        self.write(record, explanation(record, "upstream_review.waiting_ci_or_review"))
        self.assertEqual(migration.migrate(self.root, OPEN, now=LATER), [])

    def test_a_question_already_released_is_not_written(self):
        record = gate()
        record["processed_review_comment_ids"] = [17]
        self.write(record, explanation(record))
        self.assertEqual(migration.migrate(self.root, OPEN, now=LATER), [])


if __name__ == "__main__":
    unittest.main()
