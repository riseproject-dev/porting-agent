# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""``changed_files`` of a proposal is the net delta from ``expected_head`` to
the pushed head, for an append and for a rewrite, and the worker gate and the
check made after the push agree on it.

The live ``sample-dev--widget/3`` contribution was rejected twice for the same
rewrite: listing the paths of the series passed the worker gate (which
compared them with the mbox) and failed the later check (which compares them
with ``git diff --name-only expected_head head``), and listing the delta
failed the gate.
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

SCOPE = [".github/workflows/*", "src/*"]


class TestChangedFilesContract(_ForkFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        helpers.without_review_loop(self)
        self.task["allowed_paths"] = list(SCOPE)

    def gate(self, operation, changed, mbox):
        value = gate_proposal(mbox) | {"operation": operation, "changed_files": changed,
                                       "patch_digest": hashlib.sha256(mbox).hexdigest()}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "patches.mbox"
            path.write_bytes(mbox)
            return worker_gate.validate(gate_task() | {"allowed_paths": list(SCOPE)}, value, path)

    def deliver(self, series, files, operation="append"):
        """Push ``series`` (mbox, bundle, head) claiming ``files`` and run the
        checks made after the push."""
        mbox, bundle, head = series
        base = self.task["expected_head"] if operation == "append" else self.base
        _prepared, outcome = self.push_series(
            self.proposal(head, mbox, changed_files=files, operation=operation,
                          reconstruction_base=base), mbox, bundle)
        return outcome

    def land(self, series, files):
        outcome = self.deliver(series, files)
        self.assertEqual((outcome["status"], outcome["check"]["status"]), ("pushed", "accepted"),
                         outcome)
        head = self.fork_head()
        self.record["fork"]["head_sha"] = head
        self.task.update(expected_head=head, revision=1)
        self.record["revision"] = 1
        self.record["active_task"]["revision"] = 1
        return head

    def rewrite(self, *steps):
        return self.series(*steps, start=self.base)

    def test_a_rewrite_that_retouches_a_file_on_the_branch_passes_both_gates_with_the_delta(self):
        self.land(self.series({WORKFLOW: "on: [push]\njobs: {a: {}}\n"},
                              {"src/a.c": "int a = 1;\n"}), [WORKFLOW, "src/a.c"])
        # The rewrite touches both files again, but its tree differs from the
        # branch in `src/a.c` alone.
        rewrite = self.rewrite({WORKFLOW: "on: [push]\njobs: {a: {}}\n"}, {"src/a.c": "int a = 2;\n"})
        delta = ["src/a.c"]
        self.assertEqual(self.gate("rewrite", delta, rewrite[0])["changed_files"], delta)
        outcome = self.deliver(rewrite, delta, "rewrite")
        self.assertEqual(outcome["check"], {"status": "accepted", "changed_files": delta})

    def test_the_paths_of_the_series_are_not_the_delta_of_a_rewrite(self):
        self.land(self.series({WORKFLOW: "on: [push]\njobs: {a: {}}\n"},
                              {"src/a.c": "int a = 1;\n"}), [WORKFLOW, "src/a.c"])
        rewrite = self.rewrite({WORKFLOW: "on: [push]\njobs: {a: {}}\n"}, {"src/a.c": "int a = 2;\n"})
        every = [WORKFLOW, "src/a.c"]
        self.gate("rewrite", every, rewrite[0])
        outcome = self.deliver(rewrite, every, "rewrite")
        self.assertEqual(outcome["check"]["status"], "rejected")
        self.assertIn("the proposal claims files", outcome["check"]["reason"])

    def test_a_rewrite_that_drops_a_file_names_it_in_the_delta(self):
        self.land(self.series({WORKFLOW: "on: [push]\njobs: {a: {}}\n"},
                              {"src/a.c": "int a = 1;\n"}), [WORKFLOW, "src/a.c"])
        # The series keeps the workflow only: `src/a.c` returns to the base,
        # which no patch of the mbox shows.
        rewrite = self.rewrite({WORKFLOW: "on: [push]\njobs: {a: {}}\n"})
        delta = ["src/a.c"]
        self.assertEqual(self.gate("rewrite", delta, rewrite[0])["series_paths"], [WORKFLOW])
        self.assertEqual(self.deliver(rewrite, delta, "rewrite")["check"]["status"], "accepted")

    def test_an_append_with_a_file_changed_then_reverted_passes_with_the_delta(self):
        series = self.series({"src/a.c": "int a = 5;\n"}, {"src/a.c": "int a;\n"},
                             {WORKFLOW: "on: [push]\njobs: {b: {}}\n"})
        delta = [WORKFLOW]
        report = self.gate("append", delta, series[0])
        self.assertEqual(report["changed_files"], delta)
        self.assertEqual(sorted(report["series_paths"]), sorted([WORKFLOW, "src/a.c"]))
        self.assertEqual(self.deliver(series, delta)["check"],
                         {"status": "accepted", "changed_files": delta})

    def test_a_changed_file_that_is_not_in_the_series_is_rejected(self):
        series = self.series({WORKFLOW: "on: [push]\njobs: {b: {}}\n"})
        with self.assertRaisesRegex(worker_gate.WorkerGateError, "mbox paths do not include"):
            self.gate("append", [WORKFLOW, "src/a.c"], series[0])
        self.assertEqual(self.deliver(series, [WORKFLOW, "src/a.c"])["check"]["status"],
                         "rejected")

    def test_every_path_of_the_series_stays_in_scope(self):
        mbox = self.series({WORKFLOW: "on: [push]\njobs: {b: {}}\n"}, {"other/x.c": "int x;\n"})[0]
        for operation in ("append", "rewrite"):
            with self.subTest(operation=operation), self.assertRaisesRegex(
                    worker_gate.WorkerGateError, "mbox paths outside approved scope"):
                self.gate(operation, [WORKFLOW], mbox)

    def test_a_rewrite_that_only_rewords_passes_both_checks_with_an_empty_claim(self):
        content = {WORKFLOW: "on: [push]\njobs: {a: {}}\n"}
        head = self.land(self.series(content), [WORKFLOW])
        git(self.agent, "reset", "-q", "--hard", self.base)
        commit_files(self.agent, content, msg="BLD: build riscv64 wheels, reworded")
        reworded = git(self.agent, "rev-parse", "HEAD").strip()
        mbox = git(self.agent, "format-patch", "--stdout", self.base).encode() + b"\n"
        bundle = self.root / "reword.bundle"
        git(self.agent, "bundle", "create", "-q", str(bundle), f"{self.base}..HEAD")
        self.assertEqual(self.gate("rewrite", [], mbox)["changed_files"], [])
        outcome = self.deliver((mbox, bundle, reworded), [], "rewrite")
        self.assertEqual(outcome["check"], {"status": "accepted", "changed_files": []})
        self.assertNotEqual(self.fork_head(), head)

    def test_an_empty_claim_cannot_skip_the_exact_check(self):
        self.land(self.series({WORKFLOW: "on: [push]\njobs: {a: {}}\n"},
                              {"src/a.c": "int a = 1;\n"}), [WORKFLOW, "src/a.c"])
        rewrite = self.rewrite({WORKFLOW: "on: [push]\njobs: {a: {}}\n"}, {"src/a.c": "int a = 2;\n"})
        outcome = self.deliver(rewrite, [], "rewrite")
        self.assertEqual(outcome["check"]["status"], "rejected")
        self.assertIn("the proposal claims files", outcome["check"]["reason"])


if __name__ == "__main__":
    unittest.main()
