# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The one-shot migration ``migrations/resume_provisioning_of_projects_without_workflows.py``:
a request whose provisioning exhausted on failed reads returns to
``queued.idle`` with ``github_failures`` started again."""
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
migration = migrate.load(ROOT, "migrations/resume_provisioning_of_projects_without_workflows.py")
OPEN = policy(read_only=False)
LATER = "2026-11-19T12:00:00+00:00"


def waiting(**over):
    rec = contribution(
        phase="queued", activity="waiting_human", revision=0,
        pending_human_action={"kind": "provisioning_exhausted", "requested_at": NOW,
                              "reminded_at": None, "escalated_at": None,
                              "counter": "github_failures"},
        **over)
    rec["budget"]["github_failures"] = {"count": 3, "since": NOW, "at": NOW,
                                        "reads": 0, "repository": 0}
    return rec


def exhausted(record, failure="read"):
    return {"schema_version": 1, "contribution_id": record["contribution_id"], "sequence": 0,
            "at": NOW, "kind": "exhaust_github_failures",
            "from": {"activity": "provisioning"}, "to": {"activity": "waiting_human"},
            "cause": {"type": "tick", "id": "provision-r0-4"}, "revision_bumped": False,
            "details": {"attempts": 3, "failure": failure, "verb": "exhaust_github_failures"}}


class TestResumeProvisioningOfProjectsWithoutWorkflows(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, record, event):
        rel = state.record_path("contributions", record)
        for path, data in ((rel, record), (state.record_path("events", event), event)):
            (self.root / path).parent.mkdir(parents=True, exist_ok=True)
            (self.root / path).write_text(canonical_json(data), encoding="utf-8")
        return rel

    def read(self, rel):
        return json.loads((self.root / rel).read_text(encoding="utf-8"))

    def test_the_wait_returns_to_queued_idle_with_the_failures_refunded(self):
        record = waiting()
        path = self.write(record, exhausted(record))
        written = migration.migrate(self.root, OPEN, now=LATER)
        self.assertEqual(len(written), 2)
        new = self.read(path)
        self.assertEqual(engine.state_key(new), "queued.idle")
        self.assertEqual(new["revision"], 1)
        self.assertIsNone(new["pending_human_action"])
        self.assertEqual(new["budget"]["github_failures"]["count"], 0)
        recorded = self.read(written[1])
        self.assertEqual((recorded["kind"], recorded["cause"]["type"]),
                         (migration.KIND, "migration"))
        self.assertEqual(recorded["sequence"], 1)
        self.assertEqual(recorded["details"]["refunded"], {"github_failures": 3})

    def test_an_exhaustion_of_other_failures_is_not_written(self):
        record = waiting()
        self.write(record, exhausted(record, failure="unconfirmed"))
        self.assertEqual(migration.migrate(self.root, OPEN, now=LATER), [])

    def test_other_waits_are_not_written(self):
        record = waiting()
        record["pending_human_action"]["kind"] = "provisioning_failed"
        record["pending_human_action"]["counter"] = None
        self.write(record, exhausted(record))
        self.assertEqual(migration.migrate(self.root, OPEN, now=LATER), [])


if __name__ == "__main__":
    unittest.main()
