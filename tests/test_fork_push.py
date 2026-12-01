# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The push of a worker run's commits, end to end against local bare
repositories: prepare (no token), push (one fork, with a lease on the
expected head), and the checks made on the pushed commits."""

import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import fork_push
import tasks
from tests.helpers import commit_files, contribution, git, init_repo

NOW = "2026-11-18T12:00:00+00:00"
KEY = tasks.task_key("example--proj/12", 0, 0, "development_repair")
FORK = "riseproject-upstreaming/proj"
WORKFLOW = ".github/workflows/wheels.yml"


class _ForkFixture:
    """An upstream and a fork as bare repositories, the worker's checkout of
    the fork, and the record, task and proposal of one patch task."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.root = root
        up_task = init_repo(root / "up-work")
        self.base = commit_files(up_task, {WORKFLOW: "on: [push]\njobs: {}\n",
                                           "src/a.c": "int a;\n"})
        for name in ("example/proj", FORK):
            bare = root / f"{name}.git"
            bare.parent.mkdir(parents=True, exist_ok=True)
            git(root, "init", "-q", "--bare", "-b", "main", str(bare))
            git(up_task, "push", "-q", str(bare), "HEAD:refs/heads/main",
                "HEAD:refs/heads/riscv64-dev")
        self.fork_bare = root / f"{FORK}.git"
        self._saved = (fork_push.URL_TEMPLATE, list(fork_push.TEST_EXTRA_CONFIG))
        fork_push.URL_TEMPLATE = f"file://{root}/{{}}.git"
        fork_push.TEST_EXTRA_CONFIG[:] = ["-c", "protocol.file.allow=always"]
        self.agent = root / "agent"
        git(root, "clone", "-q", "-b", "riscv64-dev", str(self.fork_bare), str(self.agent))
        self.record = contribution()
        self.record["upstream"]["base_sha"] = self.base
        self.record["fork"]["head_sha"] = self.base
        self.record["active_task"] = {
            "dedupe_key": KEY, "task": "development_repair", "revision": 0, "generation": 0,
            "attempt": 1, "requested_at": NOW, "deadline_at": "2026-11-24T09:00:00+00:00",
            "dispatched_run_id": None, "reason_ids": ["ci-1"], "feedback_evidence_ids": []}
        self.task = {"contribution_id": self.record["contribution_id"], "revision": 0,
                     "expected_head": self.base, "fork": FORK, "fork_repository_id": 2,
                     "allowed_operations": ["append", "rewrite"],
                     "allowed_paths": [".github/workflows/*", "src/*"], "reason_ids": ["ci-1"],
                     "ref": "riscv64-dev", "generation": 0, "dedupe_key": KEY,
                     "task": "development_repair"}
        self.work_n = 0

    def tearDown(self):
        fork_push.URL_TEMPLATE, extra = self._saved
        fork_push.TEST_EXTRA_CONFIG[:] = extra
        self.tmp.cleanup()

    def series(self, *steps, start=None):
        """Commit ``steps`` on the agent's checkout from ``start`` (the
        expected head): the mbox of the series, its bundle and its head."""
        start = start or self.task["expected_head"]
        git(self.agent, "reset", "-q", "--hard", start)
        for files in steps:
            commit_files(self.agent, files, msg="BLD: build riscv64 wheels")
        head = git(self.agent, "rev-parse", "HEAD").strip()
        mbox = git(self.agent, "format-patch", "--stdout", start).encode() + b"\n"
        bundle = self.root / f"series-{head[:8]}.bundle"
        git(self.agent, "bundle", "create", "-q", str(bundle), f"{start}..HEAD")
        return mbox, bundle, head

    def proposal(self, head, mbox, **over):
        p = {"schema_version": 1, "contribution_id": self.record["contribution_id"],
             "outcome": "patch", "expected_revision": self.task["revision"],
             "expected_head": self.task["expected_head"], "operation": "append",
             "diagnosis": "add riscv64 row", "progress": "requirement_fixed",
             "changed_files": [WORKFLOW], "patch_digest": hashlib.sha256(mbox).hexdigest(),
             "ref": "riscv64-dev", "reconstruction_base": self.task["expected_head"],
             "fork_repository_id": 2, "reason_ids": ["ci-1"], "head": head}
        p.update(over)
        return p

    def fork_head(self):
        return git(self.fork_bare, "rev-parse", "refs/heads/riscv64-dev").strip()

    def work(self):
        self.work_n += 1
        return self.root / f"work-{self.work_n}"

    def prepare(self, proposal, bundle, *, observed=None, repo=None):
        return fork_push.prepare(
            record=self.record, task=self.task, proposal=proposal, bundle=bundle,
            work=self.current, observe_head=lambda: observed or self.fork_head(),
            fork_lookup=lambda _name: repo or {"id": 2, "full_name": FORK})

    def push_series(self, proposal, mbox, bundle, *, gate=None):
        """prepare, push and check, as the push job runs them."""
        self.current = self.work()
        prepared = self.prepare(proposal, bundle)
        if not prepared["push"]:
            return prepared, None
        outcome = fork_push.push(prepared, work=self.current, token=None)
        if outcome["status"] == "pushed":
            path = self.root / "patches.mbox"
            path.write_bytes(mbox)
            with mock.patch("worker_gate.validate",
                            return_value=gate or {"status": "accepted"}):
                outcome["check"] = fork_push.check(
                    record=self.record, task=self.task, proposal=proposal, prepared=prepared,
                    work=self.current, mbox=path, report=None, agent_log=None)
        return prepared, outcome


class TestPush(_ForkFixture, unittest.TestCase):
    def test_the_commits_are_pushed_as_committed_and_read_back(self):
        mbox, bundle, head = self.series({WORKFLOW: "on: [push]\njobs: {riscv64: {}}\n"})
        prepared, outcome = self.push_series(self.proposal(head, mbox), mbox, bundle)
        self.assertEqual((prepared["push"], prepared["workflows"]), (True, True))
        self.assertEqual((outcome["status"], outcome["head"]), ("pushed", head))
        # The Result names the head that is on the branch: the same commit.
        self.assertEqual(self.fork_head(), head)
        self.assertEqual(outcome["check"], {"status": "accepted", "changed_files": [WORKFLOW]})

    def test_workflows_write_is_asked_only_for_workflow_changes(self):
        mbox, bundle, head = self.series({"src/a.c": "int a = 1;\n"})
        self.current = self.work()
        prepared = self.prepare(self.proposal(head, mbox, changed_files=["src/a.c"]), bundle)
        self.assertEqual((prepared["push"], prepared["workflows"]), (True, False))
        # A workflow changed and changed back is still a workflow change of a
        # commit, which GitHub checks commit by commit.
        mbox, bundle, head = self.series({WORKFLOW: "x\n"}, {WORKFLOW: "on: [push]\njobs: {}\n"})
        self.current = self.work()
        prepared = self.prepare(self.proposal(head, mbox, changed_files=[]), bundle)
        self.assertTrue(prepared["workflows"])

    def test_a_branch_that_moved_is_never_overwritten(self):
        mbox, bundle, head = self.series({"src/a.c": "int a = 1;\n"})
        proposal = self.proposal(head, mbox, changed_files=["src/a.c"])
        self.current = self.work()
        prepared = self.prepare(proposal, bundle)
        # Someone pushes between the read and the push: the lease refuses it.
        other = self.root / "other"
        git(self.root, "clone", "-q", "-b", "riscv64-dev", str(self.fork_bare), str(other))
        moved = commit_files(other, {"README": "x\n"}, msg="human push")
        git(other, "push", "-q", "origin", "HEAD:refs/heads/riscv64-dev")
        outcome = fork_push.push(prepared, work=self.current, token=None)
        self.assertEqual((outcome["status"], outcome["failure_class"]), ("rejected", "stale"))
        self.assertEqual(self.fork_head(), moved)

    def test_a_push_that_does_not_land_is_reported(self):
        mbox, bundle, head = self.series({"src/a.c": "int a = 1;\n"})
        self.current = self.work()
        prepared = self.prepare(self.proposal(head, mbox, changed_files=["src/a.c"]), bundle)

        def refused(_work, _args, _auth):
            raise RuntimeError("HTTP 403")
        outcome = fork_push.push(prepared, work=self.current, token=None, runner=refused)
        self.assertEqual(outcome["status"], "push_failed")
        self.assertIn("HTTP 403", outcome["reason"])
        self.assertEqual(self.fork_head(), self.base)

    def test_prepare_refuses_before_any_token(self):
        mbox, bundle, head = self.series({"src/a.c": "int a = 1;\n"})
        good = self.proposal(head, mbox, changed_files=["src/a.c"])
        cases = (
            ("no head", dict(good, head=None), bundle, {}, "names no head"),
            ("another head", dict(good, head="f" * 40), bundle, {}, "does not hold the head"),
            ("no bundle", good, None, {}, "no series bundle"),
            ("moved branch", good, bundle, {"observed": "e" * 40}, "final check"),
            ("another fork", good, bundle, {"repo": {"id": 3, "full_name": FORK}},
             "identity changed"),
            ("another revision", dict(good, expected_revision=4), bundle, {}, "revision"),
        )
        for name, proposal, path, kwargs, why in cases:
            with self.subTest(case=name):
                self.current = self.work()
                prepared = self.prepare(proposal, path, **kwargs)
                self.assertFalse(prepared["push"])
                self.assertIn(why, prepared["reason"])
        self.assertEqual(self.fork_head(), self.base)
        # A paused record is never written.
        self.record["paused"] = True
        self.current = self.work()
        self.assertIn("paused", self.prepare(good, bundle)["reason"])

    def test_a_no_change_result_pushes_nothing(self):
        self.current = self.work()
        prepared = self.prepare(self.proposal(None, b"", outcome="no_change", operation="none",
                                              changed_files=[], patch_digest=None), None)
        self.assertEqual((prepared["push"], prepared["status"]), (False, "no_change"))


class TestChecksAfterThePush(_ForkFixture, unittest.TestCase):
    def test_a_failed_gate_rejects_the_pushed_head_and_keeps_it(self):
        mbox, bundle, head = self.series({WORKFLOW: "on: [push]\njobs: {riscv64: {}}\n"})
        with mock.patch("worker_gate.validate",
                        side_effect=__import__("worker_gate").ReviewLoopRejected("a P0 is open")):
            self.current = self.work()
            prepared = self.prepare(self.proposal(head, mbox), bundle)
            outcome = fork_push.push(prepared, work=self.current, token=None)
            path = self.root / "patches.mbox"
            path.write_bytes(mbox)
            check = fork_push.check(record=self.record, task=self.task,
                                    proposal=self.proposal(head, mbox), prepared=prepared,
                                    work=self.current, mbox=path, report=None, agent_log=None)
        self.assertEqual(outcome["status"], "pushed")
        self.assertEqual((check["status"], check["stage"]), ("rejected", "review_loop"))
        self.assertEqual(self.fork_head(), head)

    def test_the_reviewed_series_must_be_the_pushed_one(self):
        reviewed, _bundle, _head = self.series({WORKFLOW: "on: [push]\njobs: {a: {}}\n"})
        mbox, bundle, head = self.series({WORKFLOW: "on: [push]\njobs: {b: {}}\n"})
        _prepared, outcome = self.push_series(self.proposal(head, reviewed), reviewed, bundle)
        self.assertEqual(outcome["status"], "pushed")
        self.assertEqual(outcome["check"]["stage"], "series")

    def test_a_path_outside_the_scope_is_rejected_after_the_push(self):
        mbox, bundle, head = self.series({"other/x.c": "int x;\n"})
        _prepared, outcome = self.push_series(self.proposal(head, mbox, changed_files=["other/x.c"]),
                                      mbox, bundle)
        self.assertEqual((outcome["status"], outcome["check"]["stage"]), ("pushed", "scope"))
        self.assertIn("outside the approved patch surface", outcome["check"]["reason"])
        self.assertEqual(self.fork_head(), head)


if __name__ == "__main__":
    unittest.main()
