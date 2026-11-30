# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The record migration that returns a contribution whose provisioning stopped
on a fork of its own fork network, before forks were shared, to provisioning.

The live case is ``example-org--widget/6``: in `provisioning.waiting_human` with
`provisioning_operation_failed` since its provisioning (operation
``op-8808c6cf242319067b0e3ce0``, targeting ``riscv64-dev``) found
``riseproject-upstreaming/widget``, a fork of ``sample-dev/widget``
(``tests/fixtures/live-widget-fork-clash``, as committed)."""

from __future__ import annotations

import copy
import json
import shutil
import tempfile
import unittest
from pathlib import Path

import engine
import state
import status_ledger
from tests.helpers import NOW, policy

LIVE = Path(__file__).parent / "fixtures" / "live-widget-fork-clash"
FORK = "riseproject-upstreaming/widget"


def load(name: str) -> dict:
    return json.loads((LIVE / name).read_text())


class TestSharedForkResume(unittest.TestCase):
    PATH = ".state/contributions/example-org--widget--6.json"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.live = load("example-org--widget--6.json")
        self.op = load("op-8808c6cf242319067b0e3ce0.json")
        shutil.copytree(LIVE, self.root / ".state/events/example-org--widget--6",
                        ignore=lambda d, names: [n for n in names if not n[0].isdigit()])
        self.write(self.live, self.op)

    def write(self, record, op):
        path = self.root / self.PATH
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record, indent=2, sort_keys=True))
        ops = self.root / ".state/operations"
        ops.mkdir(parents=True, exist_ok=True)
        (ops / f"{op['operation_id']}.json").write_text(json.dumps(op, indent=2, sort_keys=True))

    def test_the_live_record_returns_to_provisioning(self):
        self.assertEqual(state.pending_record_migrations(self.root, policy()), [self.PATH])
        written = state.apply_pending_record_migrations(self.root, policy(), now=NOW)
        self.assertEqual(len(written), 2)
        record = json.loads((self.root / self.PATH).read_text())
        self.assertEqual(engine.state_key(record), "provisioning.idle")
        self.assertIsNone(record["pending_human_action"])
        self.assertEqual({k for k in record if record[k] != self.live[k]},
                         {"activity", "pending_human_action", "updated_at"})
        [event] = [e for e in state.contribution_events(self.root, "example-org--widget/6")
                   if e["kind"] == state.SHARED_FORK_MIGRATED]
        self.assertEqual(event["sequence"], 8)
        self.assertEqual(event["details"]["operation"], self.op["operation_id"])
        self.assertFalse(event["revision_bumped"])
        self.assertIn("no human action", status_ledger.render(event, record, "https://x"))
        # Idempotent.
        self.assertEqual(state.apply_pending_record_migrations(self.root, policy(), now=NOW), [])

    def test_a_recorded_clash_resumes_only_for_the_same_network(self):
        for case, resumes in (("same_network", True), ("other_network", False),
                              ("not_a_fork", False), ("archived", False)):
            with self.subTest(case=case):
                op = copy.deepcopy(self.op)
                op["external_ids"]["provision_clash"] = json.dumps({"case": case, "fork": FORK})
                op["target"]["ref"] = "riscv64-example-org-dev"
                self.assertEqual(state.shared_fork_failure(self.live, [op]) is not None, resumes)

    def test_other_failures_and_states_are_kept(self):
        op = copy.deepcopy(self.op)
        op["external_ids"]["provision_failure"] = "branch_conflict"
        self.assertIsNone(state.shared_fork_failure(self.live, [op]))
        # A clash read for a per-contribution branch was read under sharing.
        op = dict(copy.deepcopy(self.op), target=dict(self.op["target"], ref="riscv64-example-org-dev"))
        self.assertIsNone(state.shared_fork_failure(self.live, [op]))
        self.assertIsNone(state.shared_fork_failure(dict(self.live, paused=True), [self.op]))
        self.assertIsNone(state.shared_fork_failure(dict(self.live, revision=3), [self.op]))
        newer = dict(copy.deepcopy(self.op), operation_id="op-" + "b" * 24, status="planned",
                     updated_at="2026-11-30T13:00:00+00:00")
        self.assertIsNone(state.shared_fork_failure(self.live, [self.op, newer]))
        self.assertIsNone(state.shared_fork_failure(
            dict(self.live, pending_human_action=dict(self.live["pending_human_action"],
                                                      kind="provisioning_operation_exhausted")),
            [self.op]))


if __name__ == "__main__":
    unittest.main()
