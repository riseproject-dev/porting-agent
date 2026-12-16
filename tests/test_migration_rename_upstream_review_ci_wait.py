# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The one-shot migration ``migrations/rename_upstream_review_ci_wait.py``: a
record in ``upstream_review.waiting_ci`` takes the name
``upstream_review.waiting_ci_or_review`` and keeps everything else."""
import json
import tempfile
import unittest
from pathlib import Path

import migrate
import state
from common import canonical_json
from tests.helpers import contribution, policy

ROOT = Path(__file__).resolve().parents[1]
migration = migrate.load(ROOT, "migrations/rename_upstream_review_ci_wait.py")
OPEN = policy(read_only=False)
LATER = "2026-12-17T12:00:00+00:00"


class TestRenameUpstreamReviewCiWait(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, record):
        rel = state.record_path("contributions", record)
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(canonical_json(record), encoding="utf-8")
        return rel

    def read(self, rel):
        return json.loads((self.root / rel).read_text(encoding="utf-8"))

    def test_the_wait_takes_its_new_name_and_keeps_its_revision(self):
        before = contribution(phase="upstream_review", activity="waiting_ci_or_review",
                              revision=4)
        before["activity"] = "waiting_ci"
        rel = self.write(before)
        written = migration.migrate(self.root, OPEN, now=LATER)
        record = self.read(rel)
        self.assertIn(rel, written)
        self.assertEqual(record, dict(before, activity="waiting_ci_or_review", updated_at=LATER))
        events = [p for p in written if "/events/" in p]
        self.assertEqual(len(events), 1)
        event = self.read(events[0])
        self.assertEqual((event["kind"], event["revision_bumped"]), ("record_state_renamed", False))
        self.assertEqual((event["from"], event["to"]),
                         ({"activity": "waiting_ci"}, {"activity": "waiting_ci_or_review"}))

    def test_the_ci_wait_of_development_is_kept(self):
        rel = self.write(contribution(phase="development", activity="waiting_ci"))
        self.assertEqual(migration.migrate(self.root, OPEN, now=LATER), [])
        self.assertEqual(self.read(rel)["activity"], "waiting_ci")


if __name__ == "__main__":
    unittest.main()
