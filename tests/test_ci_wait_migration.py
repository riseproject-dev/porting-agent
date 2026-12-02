# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The record migration that returns a contribution asked for CI that never
started on its head (`head_ci_missing`) before the CI bootstrap of a pushed
head existed to `development.waiting_ci`, so the controller bootstraps it.

`linka-cloud--d2vm/7` took `require_head_ci` two hours after the worker
pushed d4101f7: `ci.yaml` was active and matched the base, and GitHub started
no `pull_request` run for the push."""

import copy
import json
import tempfile
import unittest
from pathlib import Path

import engine
import lifecycle
import state
import status_ledger
from tests.helpers import contribution, policy

POLICY = policy()
NOW = "2026-12-02T19:40:00+00:00"
PATH = ".state/contributions/example--proj--12.json"
ASKED = "2026-12-02T19:09:25+00:00"


def asked(at=ASKED, kind=lifecycle.HEAD_CI_MISSING_ACTION):
    return contribution(activity="waiting_human", updated_at=at, pending_human_action={
        "kind": kind, "requested_at": at, "reminded_at": None, "escalated_at": None,
        "counter": None})


class TestCiWaitMigration(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def write(self, record):
        path = self.root / PATH
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record, indent=2, sort_keys=True))

    def read(self):
        return json.loads((self.root / PATH).read_text())

    def test_it_returns_to_the_ci_wait_with_an_event(self):
        before = asked()
        self.write(before)
        self.assertEqual(state.pending_record_migrations(self.root, POLICY), [PATH])
        written = state.apply_pending_record_migrations(self.root, POLICY, now=NOW)
        self.assertEqual(len(written), 2)
        record = self.read()
        self.assertEqual(engine.state_key(record), "development.waiting_ci")
        self.assertIsNone(record["pending_human_action"])
        self.assertEqual(record["revision"], before["revision"])
        self.assertEqual({k for k in record if record[k] != before[k]},
                         {"activity", "pending_human_action", "updated_at"})
        [event] = [e for e in state.contribution_events(self.root, before["contribution_id"])
                   if e["kind"] == state.CI_WAIT_MIGRATED]
        self.assertEqual(event["cause"], {"type": "migration", "id": state.CI_WAIT_MIGRATION})
        self.assertEqual(event["details"]["to_state"], "development.waiting_ci")
        self.assertFalse(event["revision_bumped"])
        self.assertIn("no human action", status_ledger.render(event, record, "https://x"))
        # Idempotent.
        self.assertEqual(state.apply_pending_record_migrations(self.root, POLICY, now=NOW), [])

    def test_a_later_ask_or_another_action_is_kept(self):
        self.write(asked(at=engine.CI_BOOTSTRAP_CUTOFF))
        self.assertEqual(state.pending_record_migrations(self.root, POLICY), [])
        self.write(asked(kind="ci_interrupted"))
        self.assertEqual(state.pending_record_migrations(self.root, POLICY), [])
        with self.assertRaises(state.StateError):
            state.migrate_ci_wait_resume(copy.deepcopy(asked(kind="ci_interrupted")), now=NOW)


if __name__ == "__main__":
    unittest.main()
