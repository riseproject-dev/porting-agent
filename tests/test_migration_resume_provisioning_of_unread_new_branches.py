# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The one-shot migration ``migrations/resume_provisioning_of_unread_new_branches.py``:
a new request stopped on a branch that did not read back returns to
``queued.idle``."""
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
migration = migrate.load(ROOT, "migrations/resume_provisioning_of_unread_new_branches.py")
OPEN = policy(read_only=False)
LATER = "2026-11-19T12:00:00+00:00"


def waiting(**over):
    return contribution(
        phase="queued", activity="waiting_human", revision=0, fork=None,
        pending_human_action={"kind": "provisioning_failed", "requested_at": NOW,
                              "reminded_at": None, "escalated_at": None, "counter": None},
        **over)


def stopped(record, failure="branch_conflict"):
    return {"schema_version": 1, "contribution_id": record["contribution_id"], "sequence": 0,
            "at": NOW, "kind": "require_provisioning_intervention",
            "from": {"activity": "provisioning"}, "to": {"activity": "waiting_human"},
            "cause": {"type": "tick", "id": "provision-r0-1"}, "revision_bumped": False,
            "details": {"failure": failure, "from_state": "queued.provisioning",
                        "to_state": "queued.waiting_human",
                        "verb": "require_provisioning_intervention"}}


class TestResumeProvisioningOfUnreadNewBranches(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, record, event=None):
        rel = state.record_path("contributions", record)
        items = [(rel, record)] + ([(state.record_path("events", event), event)] if event else [])
        for path, data in items:
            (self.root / path).parent.mkdir(parents=True, exist_ok=True)
            (self.root / path).write_text(canonical_json(data), encoding="utf-8")
        return rel

    def read(self, rel):
        return json.loads((self.root / rel).read_text(encoding="utf-8"))

    def test_the_wait_returns_to_queued_idle(self):
        record = waiting()
        path = self.write(record, stopped(record))
        written = migration.migrate(self.root, OPEN, now=LATER)
        self.assertEqual(len(written), 2)
        new = self.read(path)
        self.assertEqual(engine.state_key(new), "queued.idle")
        self.assertEqual(new["revision"], 1)
        self.assertIsNone(new["pending_human_action"])
        recorded = self.read(written[1])
        self.assertEqual((recorded["kind"], recorded["cause"]["type"], recorded["sequence"]),
                         (migration.KIND, "migration", 1))

    def test_other_failures_are_not_written(self):
        record = waiting()
        self.write(record, stopped(record, failure="fork_mismatch"))
        self.assertEqual(migration.migrate(self.root, OPEN, now=LATER), [])

    def test_a_fork_another_live_contribution_develops_on_is_not_written(self):
        record = waiting()
        self.write(record, stopped(record))
        other = contribution(contribution_id="other--proj/9", activity="fix_needed")
        other["fork"] = dict(other["fork"], name="riseproject-upstreaming/"
                             + record["upstream"]["full_name"].split("/", 1)[1])
        self.write(other)
        self.assertEqual(migration.migrate(self.root, OPEN, now=LATER), [])


if __name__ == "__main__":
    unittest.main()
