# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""A `{debug}` commit may change a workflow file outside the approved scope on
the development branch, and the file never joins the scope.

A repair that answers a job GitHub cancelled because no runner took it must
disable that runner in a `{debug}` commit of the job's workflow. When the plan
admitted another workflow file only, the worker gate and the check after the
push rejected that commit as outside the scope, so the worker could only ask
a human.
"""

import hashlib
import tempfile
import unittest
from pathlib import Path

from scripts import worker_gate
from tests import helpers
from tests.helpers import commit_files, git
from tests.test_fork_push import WORKFLOW, _ForkFixture
from tests.test_milestone5_worker import proposal as gate_proposal
from tests.test_milestone5_worker import task as gate_task

SCOPE = ["src/*"]
DEBUG = "{debug} ci: disable the macos-* runners on the fork"
NO_MACOS = "on: [push]\njobs: {linux: {}}\n"


class TestDebugWorkflowScope(_ForkFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        helpers.without_review_loop(self)
        self.task["allowed_paths"] = list(SCOPE)

    def commits(self, *steps):
        """Commit ``steps`` (message, files) on the agent's checkout from the
        expected head: the mbox, bundle and head of the series."""
        start = self.task["expected_head"]
        git(self.agent, "fetch", "-q", "origin")
        git(self.agent, "reset", "-q", "--hard", start)
        for message, files in steps:
            commit_files(self.agent, files, msg=message)
        head = git(self.agent, "rev-parse", "HEAD").strip()
        mbox = git(self.agent, "format-patch", "--stdout", start).encode() + b"\n"
        bundle = self.root / f"series-{head[:8]}.bundle"
        git(self.agent, "bundle", "create", "-q", str(bundle), f"{start}..HEAD")
        return mbox, bundle, head

    def gate(self, changed, mbox, **task):
        value = gate_proposal(mbox) | {"changed_files": changed,
                                       "patch_digest": hashlib.sha256(mbox).hexdigest()}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "patches.mbox"
            path.write_bytes(mbox)
            return worker_gate.validate(gate_task() | {"allowed_paths": list(SCOPE)} | task,
                                        value, path)

    def deliver(self, series, files):
        mbox, bundle, head = series
        _prepared, outcome = self.push_series(
            self.proposal(head, mbox, changed_files=files), mbox, bundle)
        return outcome

    def test_a_workflow_only_debug_commits_change_is_admitted_and_never_joins_the_scope(self):
        series = self.commits(("BLD: build riscv64", {"src/a.c": "int a = 1;\n"}),
                              (DEBUG, {WORKFLOW: NO_MACOS}))
        files = ["src/a.c", WORKFLOW]
        self.assertEqual(self.gate(files, series[0])["status"], "accepted")
        outcome = self.deliver(series, files)
        self.assertEqual(outcome["check"], {"status": "accepted", "changed_files": ["src/a.c"]})
        # A later append keeps the debug commit on the branch: the check
        # of the whole branch still admits it.
        head = self.fork_head()
        self.record["fork"]["head_sha"] = head
        self.task["expected_head"] = head
        series = self.commits(("BLD: fix b", {"src/b.c": "int b;\n"}))
        self.assertEqual(self.gate(["src/b.c"], series[0])["status"], "accepted")
        outcome = self.deliver(series, ["src/b.c"])
        self.assertEqual(outcome["check"], {"status": "accepted", "changed_files": ["src/b.c"]})

    def test_a_workflow_a_series_commit_changes_stays_outside_the_scope(self):
        series = self.commits(("BLD: build riscv64", {"src/a.c": "int a = 1;\n"}),
                              (DEBUG, {WORKFLOW: NO_MACOS}),
                              ("BLD: wheels", {WORKFLOW: "on: [push]\njobs: {riscv: {}}\n"}))
        files = ["src/a.c", WORKFLOW]
        with self.assertRaisesRegex(worker_gate.WorkerGateError, "outside approved scope"):
            self.gate(files, series[0])
        outcome = self.deliver(series, files)
        self.assertEqual(outcome["check"]["stage"], "scope")
        self.assertIn("outside the approved patch surface", outcome["check"]["reason"])

    def test_a_debug_commit_outside_the_workflows_stays_outside_the_scope(self):
        series = self.commits((DEBUG, {"docs/ci.md": "fork only\n"}))
        with self.assertRaisesRegex(worker_gate.WorkerGateError, "outside approved scope"):
            self.gate(["docs/ci.md"], series[0])
        outcome = self.deliver(series, ["docs/ci.md"])
        self.assertEqual(outcome["check"]["stage"], "scope")

    def test_an_upstream_facing_branch_admits_no_such_file(self):
        series = self.commits((DEBUG, {WORKFLOW: NO_MACOS}))
        with self.assertRaisesRegex(worker_gate.WorkerGateError, "outside approved scope"):
            self.gate([WORKFLOW], series[0], upstream_facing=True)


if __name__ == "__main__":
    unittest.main()
