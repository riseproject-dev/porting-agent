# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The one-shot migration ``migrations/rebuild_clean_head_of_debug_workflow_changes.py``:
a clean head asked of a human because its dispatched CI was interrupted on
every rerun returns to the upstream branch step of ``handoff.preparing``."""
import json
import tempfile
import unittest
from pathlib import Path

import engine
import lifecycle
import migrate
import state
from common import canonical_json
from tests.helpers import NOW, contribution, policy

ROOT = Path(__file__).resolve().parents[1]
migration = migrate.load(ROOT, "migrations/rebuild_clean_head_of_debug_workflow_changes.py")
OPEN = policy(read_only=False)
LATER = "2026-11-19T12:00:00+00:00"
CLEAN = "c" * 40


def waiting(reason="dispatched: the required workflow was dispatched on the upstream branch",
            **over):
    return contribution(
        phase="handoff", activity="waiting_human", revision=25, clean_head_sha=CLEAN,
        clean_head_ci_since=NOW, submission_rewrite_id="submission-rewrite-1",
        handoff_request={"command_id": "observation-ci-1", "head": "a" * 40, "revision": 20},
        clean_head_ci_dispatch={"dispatched": True, "head_sha": CLEAN, "reason": reason,
                                "run_id": 7, "workflow": ".github/workflows/release.yml"},
        pending_human_action={"kind": "ci_interrupted", "requested_at": NOW,
                              "reminded_at": None, "escalated_at": None,
                              "counter": "test_reruns"},
        **over)


class TestRebuildCleanHeadOfDebugWorkflowChanges(unittest.TestCase):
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

    def test_the_wait_returns_to_the_upstream_branch_step(self):
        path = self.write(waiting())
        written = migration.migrate(self.root, OPEN, now=LATER)
        self.assertEqual(len(written), 2)
        new = self.read(path)
        self.assertEqual(engine.state_key(new), "handoff.preparing")
        self.assertEqual(lifecycle.submission_step(new), lifecycle.STEP_UPSTREAM_BRANCH)
        self.assertEqual(new["revision"], 26)
        self.assertIsNone(new["pending_human_action"])
        self.assertIsNone(new["clean_head_ci_dispatch"])
        self.assertIsNone(new["clean_head_ci_since"])
        recorded = self.read(written[1])
        self.assertEqual((recorded["kind"], recorded["cause"]["type"]), (migration.KIND, "migration"))
        self.assertEqual(recorded["details"]["clean_head"], CLEAN)

    def test_other_waits_are_not_written(self):
        self.write(waiting(reason="unsupported: the required workflow cannot be dispatched"))
        self.assertEqual(migration.migrate(self.root, OPEN, now=LATER), [])

    def test_a_wait_with_passing_clean_head_ci_is_not_written(self):
        self.write(waiting(clean_head_ci_evidence_id="ci-1"))
        self.assertEqual(migration.migrate(self.root, OPEN, now=LATER), [])


if __name__ == "__main__":
    unittest.main()
