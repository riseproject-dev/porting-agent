# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The one-shot migration ``migrations/end_renamed_upstream_waits.py``: a
wait a renamed upstream repository caused returns to the state its resume
returns to."""
import json
import tempfile
import unittest
from pathlib import Path

import migrate
import state
from common import canonical_json
from tests.helpers import NOW, contribution, policy

ROOT = Path(__file__).resolve().parents[1]
migration = migrate.load(ROOT, "migrations/end_renamed_upstream_waits.py")
OPEN = policy(read_only=False)
LATER = "2026-11-19T12:00:00+00:00"


def waiting(counter=None, **over):
    return contribution(
        phase="queued", activity="waiting_human", revision=0,
        pending_human_action={"kind": "upstream_unavailable", "requested_at": NOW,
                              "reminded_at": None, "escalated_at": None, "counter": counter},
        **over)


class TestEndRenamedUpstreamWaits(unittest.TestCase):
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

    def test_the_rename_wait_returns_to_the_step(self):
        rel = self.write(waiting())
        written = migration.migrate(self.root, OPEN, now=LATER)
        record = self.read(rel)
        self.assertIn(rel, written)
        self.assertEqual((record["phase"], record["activity"], record["revision"]),
                         ("queued", "idle", 1))
        self.assertIsNone(record["pending_human_action"])
        events = [p for p in written if "/events/" in p]
        self.assertEqual(len(events), 1)
        self.assertEqual(self.read(events[0])["kind"], "record_renamed_upstream_wait_ended")

    def test_a_wait_failed_reads_caused_is_kept(self):
        rel = self.write(waiting(counter="github_failures"))
        self.assertEqual(migration.migrate(self.root, OPEN, now=LATER), [])
        self.assertEqual(self.read(rel)["activity"], "waiting_human")

    def test_a_paused_wait_is_kept(self):
        rel = self.write(waiting(paused=True, paused_by="human", paused_reason="hold"))
        self.assertEqual(migration.migrate(self.root, OPEN, now=LATER), [])
        self.assertEqual(self.read(rel)["activity"], "waiting_human")


if __name__ == "__main__":
    unittest.main()
