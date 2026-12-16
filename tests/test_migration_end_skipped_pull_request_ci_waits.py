# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The one-shot migration ``migrations/end_skipped_pull_request_ci_waits.py``:
a wait for missing CI that a pull request run with every job skipped caused
returns to ``development.waiting_ci``."""
import json
import tempfile
import unittest
from pathlib import Path

import migrate
import state
from common import STATE_ROOT, canonical_json, contribution_file_id
from tests.helpers import NOW, contribution, policy

ROOT = Path(__file__).resolve().parents[1]
migration = migrate.load(ROOT, "migrations/end_skipped_pull_request_ci_waits.py")
OPEN = policy(read_only=False)
LATER = "2026-11-19T12:00:00+00:00"


def waiting(kind="head_ci_missing", **over):
    return contribution(
        activity="waiting_human", revision=2,
        pending_human_action={"kind": kind, "requested_at": NOW,
                              "reminded_at": None, "escalated_at": None, "counter": None},
        **over)


class TestEndSkippedPullRequestCiWaits(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, record, problems=("no job executed on this head",), verb="require_head_ci"):
        rel = state.record_path("contributions", record)
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(canonical_json(record), encoding="utf-8")
        events = self.root / STATE_ROOT / "events" / contribution_file_id(record["contribution_id"])
        events.mkdir(parents=True, exist_ok=True)
        (events / "00000000.json").write_text(canonical_json({
            "kind": verb, "details": {"problems": list(problems), "head": "a" * 40,
                                      "evidence_id": "ci-2-7-1"}}), encoding="utf-8")
        return rel

    def read(self, rel):
        return json.loads((self.root / rel).read_text(encoding="utf-8"))

    def test_the_skipped_run_wait_returns_to_waiting_ci(self):
        rel = self.write(waiting())
        written = migration.migrate(self.root, OPEN, now=LATER)
        record = self.read(rel)
        self.assertIn(rel, written)
        self.assertEqual((record["phase"], record["activity"], record["revision"]),
                         ("development", "waiting_ci", 3))
        self.assertIsNone(record["pending_human_action"])
        events = [p for p in written if "/events/" in p]
        self.assertEqual(len(events), 1)
        self.assertEqual(self.read(events[0])["kind"], "record_skipped_pull_request_ci_wait_ended")

    def test_a_wait_for_another_problem_is_kept(self):
        rel = self.write(waiting(), problems=("no workflow run for this head",))
        self.assertEqual(migration.migrate(self.root, OPEN, now=LATER), [])
        self.assertEqual(self.read(rel)["activity"], "waiting_human")

    def test_another_pending_action_is_kept(self):
        rel = self.write(waiting(kind="ci_interrupted"))
        self.assertEqual(migration.migrate(self.root, OPEN, now=LATER), [])
        self.assertEqual(self.read(rel)["activity"], "waiting_human")

    def test_a_paused_wait_is_kept(self):
        rel = self.write(waiting(paused=True, paused_by="human", paused_reason="hold"))
        self.assertEqual(migration.migrate(self.root, OPEN, now=LATER), [])
        self.assertEqual(self.read(rel)["activity"], "waiting_human")


if __name__ == "__main__":
    unittest.main()
