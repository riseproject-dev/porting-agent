# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The push of a worker run's commits, end to end against local bare
repositories: prepare (no token), push (one fork, with a lease on the
expected head), and the checks made on the pushed commits."""

import hashlib
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pipeline import publisher, tasks
from scripts import fork_push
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
        self._api_request = fork_push.API_REQUEST
        from tests.helpers import FakeGitData
        self.git_data = fork_push.API_REQUEST = FakeGitData(root)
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
        fork_push.API_REQUEST = self._api_request
        self.tmp.cleanup()

    def series(self, *steps, start=None):
        """Commit ``steps`` on the agent's checkout from ``start`` (the
        expected head): the mbox of the series, its bundle and its head."""
        start = start or self.task["expected_head"]
        git(self.agent, "fetch", "-q", "origin")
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
            with mock.patch("scripts.worker_gate.validate",
                            return_value=gate or {"status": "accepted"}):
                outcome["check"] = fork_push.check(
                    record=self.record, task=self.task, proposal=proposal, prepared=prepared,
                    work=self.current, mbox=path, report=None, agent_log=None)
        return prepared, outcome


class TestPush(_ForkFixture, unittest.TestCase):
    def test_the_commits_are_pushed_signed_and_read_back(self):
        mbox, bundle, head = self.series({WORKFLOW: "on: [push]\njobs: {riscv64: {}}\n"},
                                         {"src/a.c": None, "src/b.c": "int b;\n"})
        changed = [WORKFLOW, "src/a.c", "src/b.c"]
        prepared, outcome = self.push_series(self.proposal(head, mbox, changed_files=changed),
                                             mbox, bundle)
        self.assertEqual((prepared["push"], prepared["workflows"]), (True, True))
        # The Result names the head that is on the branch: the delivered
        # series created again through the Git Data API, which signs it.
        self.assertEqual((outcome["status"], outcome["series_head"]), ("pushed", head))
        self.assertNotEqual(outcome["head"], head)
        self.assertEqual(self.fork_head(), outcome["head"])
        self.assertIsNone(fork_push.signed_image_problem(self.current, start=self.base,
                                                         image=outcome["head"], head=head))
        self.assertEqual(git(self.fork_bare, "log", "--format=%an|%G?", f"{self.base}..riscv64-dev")
                         .splitlines(), ["riseproject-upstreaming[bot]|N"] * 2)
        self.assertIn("gpgsig", git(self.fork_bare, "cat-file", "commit", outcome["head"]))
        # Each commit: its new blobs, its tree, the commit and its read-back.
        self.assertEqual(self.git_data.calls,
                         [("POST", "blobs"), ("POST", "trees"), ("POST", "commits"),
                          ("GET", "commits")]
                         + [("POST", "blobs"), ("POST", "trees"), ("POST", "commits"),
                            ("GET", "commits")])
        self.assertEqual(outcome["check"], {"status": "accepted",
                                            "changed_files": [WORKFLOW, "src/a.c", "src/b.c"]})

    def test_a_series_that_cannot_be_signed_is_not_pushed(self):
        mbox, bundle, head = self.series({"src/a.c": "int a = 1;\n"})
        proposal = self.proposal(head, mbox, changed_files=["src/a.c"])
        for fault, status in (("fail", "push_failed"), ("tamper", "push_failed"),
                              ("unsigned", "push_failed")):
            with self.subTest(fault):
                self.git_data.fail = self.git_data.tamper = None
                self.git_data.unsigned = False
                if fault == "unsigned":
                    self.git_data.unsigned = True
                else:
                    setattr(self.git_data, fault, "commits")
                self.current = self.work()
                prepared = self.prepare(proposal, bundle)
                outcome = fork_push.push(prepared, work=self.current, token=None,
                                         runner=lambda *_a: self.fail("pushed"))
                self.assertEqual((outcome["status"], outcome["failure_class"], outcome["head"]),
                                 (status, "infrastructure", head))
                self.assertIn("could not be signed", outcome["reason"])
                self.assertEqual(self.fork_head(), self.base)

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
        with mock.patch("scripts.fork_push.time.sleep") as sleep:
            outcome = fork_push.push(prepared, work=self.current, token=None, runner=refused)
        self.assertEqual(outcome["status"], "push_failed")
        self.assertIn("HTTP 403", outcome["reason"])
        self.assertEqual(self.fork_head(), self.base)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], list(fork_push.PUSH_WAITS))

    def test_a_refused_push_is_sent_again_with_the_same_token_and_lease(self):
        mbox, bundle, head = self.series({"src/a.c": "int a = 1;\n"})
        self.current = self.work()
        prepared = self.prepare(self.proposal(head, mbox, changed_files=["src/a.c"]), bundle)
        calls = []

        def once_refused(work, args, auth):
            calls.append((args, auth))
            if len(calls) == 1:
                return subprocess.CompletedProcess([], 128, b"", b"returned error: 403")
            return fork_push._git(work, "push", "--porcelain", fork_push._url(FORK), *args,
                                  check=False, env=auth)
        with mock.patch("scripts.fork_push.time.sleep") as sleep:
            outcome = fork_push.push(prepared, work=self.current, token=None, runner=once_refused)
        self.assertEqual((outcome["status"], self.fork_head(), outcome["series_head"]),
                         ("pushed", outcome["head"], head))
        # The same signed head, the same token, and the same lease.
        self.assertEqual(calls[0], calls[1])
        sleep.assert_called_once_with(fork_push.PUSH_WAITS[0])

    def test_a_branch_that_moved_during_a_refused_push_is_not_pushed_again(self):
        mbox, bundle, head = self.series({"src/a.c": "int a = 1;\n"})
        self.current = self.work()
        prepared = self.prepare(self.proposal(head, mbox, changed_files=["src/a.c"]), bundle)
        other = self.root / "other"
        git(self.root, "clone", "-q", "-b", "riscv64-dev", str(self.fork_bare), str(other))
        moved, calls = commit_files(other, {"README": "x\n"}, msg="human push"), []

        def refused(_work, _args, _auth):
            calls.append(1)
            git(other, "push", "-q", "origin", "HEAD:refs/heads/riscv64-dev")
            raise RuntimeError("HTTP 403")
        outcome = fork_push.push(prepared, work=self.current, token=None, runner=refused)
        self.assertEqual((outcome["status"], outcome["failure_class"]), ("rejected", "stale"))
        self.assertEqual((len(calls), self.fork_head()), (1, moved))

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
            ("another series base", dict(good, reconstruction_base="a" * 40), bundle, {},
             f"reconstruction_base must be the task's expected_head ({self.base}) for append"),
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

    def test_a_read_only_policy_pushes_nothing(self):
        mbox, bundle, head = self.series({"src/a.c": "int a = 1;\n"})
        self.current = self.work()
        prepared = fork_push.prepare(
            record=self.record, task=self.task, bundle=bundle, work=self.current,
            proposal=self.proposal(head, mbox, changed_files=["src/a.c"]),
            observe_head=self.fork_head, fork_lookup=lambda _name: {"id": 2, "full_name": FORK},
            policy={"read_only": True})
        self.assertEqual((prepared["push"], prepared["status"], prepared["failure_class"]),
                         (False, "rejected", "stale"))
        self.assertIn("read-only", prepared["reason"])
        self.assertEqual(self.fork_head(), self.base)

    def test_the_job_can_run_again_after_its_push_landed(self):
        """A branch already at a signed image of the delivered head is this
        Result's own push: prepare accepts it, push signs and pushes
        nothing, and the checks run."""
        mbox, bundle, head = self.series({"src/a.c": "int a = 1;\n"})
        proposal = self.proposal(head, mbox, changed_files=["src/a.c"])
        _prepared, first = self.push_series(proposal, mbox, bundle)
        self.assertEqual((first["status"], self.fork_head()), ("pushed", first["head"]))
        self.current = self.work()
        prepared = self.prepare(proposal, bundle)
        self.assertEqual((prepared["push"], prepared["already_pushed"], prepared["signed_head"]),
                         (True, True, first["head"]))
        self.git_data.calls.clear()

        def never(_work, _args, _auth):
            raise AssertionError("a landed push is not pushed again")
        again = fork_push.push(prepared, work=self.current, token=None, runner=never)
        self.assertEqual((again["status"], again["head"], again["series_head"]),
                         ("pushed", first["head"], head))
        self.assertEqual(self.git_data.calls, [])
        # Any other head on the branch is still a branch that moved.
        self.current = self.work()
        self.assertIn("final check",
                      self.prepare(proposal, bundle, observed="e" * 40)["reason"])

    def test_one_failed_read_back_does_not_hide_a_landed_push(self):
        mbox, bundle, head = self.series({"src/a.c": "int a = 1;\n"})
        self.current = self.work()
        prepared = self.prepare(self.proposal(head, mbox, changed_files=["src/a.c"]), bundle)
        real, calls = fork_push.read_branch, []

        def flaky(*args):
            calls.append(1)
            if len(calls) in (1, 2):  # the read before the push, then the first read-back
                raise fork_push.PushInfraError("HTTP 502")
            return real(*args)
        with mock.patch("scripts.fork_push.read_branch", side_effect=flaky), \
                mock.patch("scripts.fork_push.time.sleep"):
            outcome = fork_push.push(prepared, work=self.current, token=None)
        self.assertEqual((outcome["status"], self.fork_head()), ("pushed", outcome["head"]))
        # A branch that cannot be read at all is reported, never guessed.
        with mock.patch("scripts.fork_push.read_branch",
                        side_effect=fork_push.PushInfraError("HTTP 502")), \
                mock.patch("scripts.fork_push.time.sleep"):
            outcome = fork_push.push(prepared, work=self.current, token=None)
        self.assertEqual(outcome["status"], "push_failed")
        self.assertIn("could not be read back", outcome["reason"])

    def test_a_no_change_result_pushes_nothing(self):
        self.current = self.work()
        prepared = self.prepare(self.proposal(None, b"", outcome="no_change", operation="none",
                                              changed_files=[], patch_digest=None), None)
        self.assertEqual((prepared["push"], prepared["status"]), (False, "no_change"))


class TestChecksAfterThePush(_ForkFixture, unittest.TestCase):
    def test_a_failed_gate_rejects_the_pushed_head_and_keeps_it(self):
        mbox, bundle, head = self.series({WORKFLOW: "on: [push]\njobs: {riscv64: {}}\n"})
        with mock.patch("scripts.worker_gate.validate",
                        side_effect=__import__("scripts.worker_gate", fromlist=["x"]).ReviewLoopRejected("a P0 is open")):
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
        self.assertEqual((self.fork_head(), outcome["series_head"]), (outcome["head"], head))

    def test_the_reviewed_series_must_be_the_pushed_one(self):
        reviewed, _bundle, _head = self.series({WORKFLOW: "on: [push]\njobs: {a: {}}\n"})
        mbox, bundle, head = self.series({WORKFLOW: "on: [push]\njobs: {b: {}}\n"})
        _prepared, outcome = self.push_series(self.proposal(head, reviewed), reviewed, bundle)
        self.assertEqual(outcome["status"], "pushed")
        self.assertEqual(outcome["check"]["stage"], "series")

    def test_the_reviewed_series_must_say_what_the_pushed_commits_say(self):
        """The same commit names are not enough: the gate and the reviewers
        read the mbox, so its messages and diffs are those of the commits."""
        mbox, bundle, head = self.series({"src/a.c": "int a = 1;\n"})
        proposal = self.proposal(head, mbox, changed_files=["src/a.c"])
        self.assertIn(b"BLD: build riscv64 wheels", mbox)
        self.assertIn(b"+int a = 1;", mbox)
        cases = (
            ("message", mbox.replace(b"BLD: build riscv64 wheels", b"BLD: reviewed wording"),
             "message of commit"),
            ("diff", mbox.replace(b"+int a = 1;", b"+int a = 2;"), "is not the change"),
            ("no diff", mbox.replace(b"-int a;", b"-int b;"), "does not apply"),
        )
        for name, doctored, why in cases:
            with self.subTest(case=name):
                _prepared, outcome = self.push_series(
                    dict(proposal, patch_digest=hashlib.sha256(doctored).hexdigest()),
                    doctored, bundle)
                self.assertEqual((outcome["status"], outcome["check"]["stage"]),
                                 ("pushed", "series"))
                self.assertIn(why, outcome["check"]["reason"])
        # Several commits, a wrapped message and a deleted file are one series.
        git(self.agent, "reset", "-q", "--hard", self.base)
        commit_files(self.agent, {"src/b.c": "int b;\n"}, msg="[riscv64] BLD: add b\n\n"
                     "A body that is long enough to be wrapped by nothing at all, with\n"
                     "two lines.\n---\nA line after a separator.\n\n"
                     "Signed-off-by: A <a@example.org>")
        git(self.agent, "rm", "-q", "src/a.c")
        git(self.agent, "commit", "-q", "-m", "BLD: drop a")
        head = git(self.agent, "rev-parse", "HEAD").strip()
        mbox = git(self.agent, "format-patch", "--stdout", self.base).encode()
        self.current = self.work()
        fork_push.publisher.fresh_workspace(self.current)
        fork_push._git(self.current, "fetch", "--quiet", str(self.agent), head)
        self.assertIsNone(fork_push.series_problem(self.current, self.base, head, mbox))

    def test_a_check_that_cannot_run_says_why(self):
        mbox, bundle, head = self.series({"src/a.c": "int a = 1;\n"})
        proposal = self.proposal(head, mbox, changed_files=["src/a.c"])
        self.current = self.work()
        prepared = self.prepare(proposal, bundle)
        with mock.patch("scripts.worker_gate.validate", side_effect=KeyError("review_loop")):
            check = fork_push.check(record=self.record, task=self.task, proposal=proposal,
                                    prepared=prepared, work=self.current,
                                    mbox=self.root / "missing.mbox", report=None, agent_log=None)
        self.assertEqual((check["status"], check["stage"]), ("rejected", "check"))
        self.assertIn("could not run", check["reason"])

    def test_a_review_scope_extension_is_an_exact_path(self):
        self.task["review_scope_extension"] = True
        mbox, bundle, head = self.series({"docs/riscv64.md": "notes\n"})
        _prepared, outcome = self.push_series(
            self.proposal(head, mbox, changed_files=["docs/riscv64.md"]), mbox, bundle)
        self.assertEqual(outcome["check"],
                         {"status": "accepted", "changed_files": ["docs/riscv64.md"]})
        # A file whose name is a pattern would join the scope as one.
        self.task["expected_head"] = self.record["fork"]["head_sha"] = self.fork_head()
        mbox, bundle, head = self.series({"docs/*": "x\n"})
        _prepared, outcome = self.push_series(
            self.proposal(head, mbox, changed_files=["docs/*"]), mbox, bundle)
        self.assertEqual((outcome["status"], outcome["check"]["stage"]), ("pushed", "scope"))
        self.assertIn("must be exact paths", outcome["check"]["reason"])

    def test_a_path_outside_the_scope_is_rejected_after_the_push(self):
        mbox, bundle, head = self.series({"other/x.c": "int x;\n"})
        _prepared, outcome = self.push_series(self.proposal(head, mbox, changed_files=["other/x.c"]),
                                      mbox, bundle)
        self.assertEqual((outcome["status"], outcome["check"]["stage"]), ("pushed", "scope"))
        self.assertIn("outside the approved patch surface", outcome["check"]["reason"])
        self.assertEqual(self.fork_head(), outcome["head"])


class TestFetchObjectChecks(unittest.TestCase):
    """``_fetch`` checks every fetched object, blobless or full, and lets
    through only a malformed time zone, which old commits of real projects
    carry."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self._saved = (fork_push.URL_TEMPLATE, list(fork_push.TEST_EXTRA_CONFIG))
        fork_push.URL_TEMPLATE = f"file://{self.root}/{{}}.git"
        fork_push.TEST_EXTRA_CONFIG[:] = ["-c", "protocol.file.allow=always"]
        work = init_repo(self.root / "up-work")
        self.base = commit_files(work, {"a.txt": "a\n"})
        self.tree = git(work, "rev-parse", f"{self.base}^{{tree}}")
        self.bare = self.root / "example/proj.git"
        self.bare.parent.mkdir(parents=True)
        git(self.root, "init", "-q", "--bare", "-b", "main", str(self.bare))
        git(work, "push", "-q", str(self.bare), "HEAD:refs/heads/main")
        self.n = 0

    def tearDown(self):
        fork_push.URL_TEMPLATE, extra = self._saved
        fork_push.TEST_EXTRA_CONFIG[:] = extra
        self.tmp.cleanup()

    def commit_with(self, ident: str) -> str:
        """A commit on ``main`` of the remote whose author and committer
        line is ``ident``, written as is."""
        raw = (f"tree {self.tree}\nparent {self.base}\nauthor {ident}\n"
               f"committer {ident}\n\nold commit\n")
        sha = subprocess.run(["git", "-C", str(self.bare), "hash-object", "-t", "commit",
                              "--literally", "-w", "--stdin"], input=raw.encode(), check=True,
                             capture_output=True).stdout.decode().strip()
        git(self.bare, "update-ref", "refs/heads/main", sha)
        return sha

    def fetch(self, sha: str, *, blobless: bool) -> Path:
        if blobless:
            fork_push.TEST_EXTRA_CONFIG[:] += ["-c", "uploadpack.allowFilter=true"]
        self.n += 1
        work = publisher.fresh_workspace(self.root / f"work-{self.n}")
        fork_push._fetch(work, fork_push._url("example/proj"), sha, {})
        return work

    def test_the_safe_config_downgrades_only_the_time_zone_check(self):
        fsck = [publisher.SAFE_GIT_CONFIG[i + 1] for i, v in enumerate(publisher.SAFE_GIT_CONFIG)
                if v == "-c" and "fsck" in publisher.SAFE_GIT_CONFIG[i + 1].lower()]
        self.assertEqual(fsck, ["transfer.fsckObjects=true", "fetch.fsckObjects=true",
                                "fetch.fsck.badTimezone=ignore", "fsck.badTimezone=ignore"])
        self.assertEqual(fork_push.UNCHECKED_FETCH,
                         ["-c", "transfer.fsckObjects=false", "-c", "fetch.fsckObjects=false"])

    def test_a_commit_with_a_bad_time_zone_is_fetched(self):
        sha = self.commit_with("A <a@example.com> 1200000000 +05030")
        for blobless in (False, True):
            with self.subTest(blobless=blobless):
                work = self.fetch(sha, blobless=blobless)
                self.assertEqual(fork_push._git(work, "cat-file", "-t", sha).stdout, b"commit\n")

    def test_any_other_malformed_object_fails_the_fetch(self):
        sha = self.commit_with("A <a@example.com 1200000000 +0000")
        for blobless in (False, True):
            with self.subTest(blobless=blobless):
                with self.assertRaisesRegex(fork_push.PushInfraError, "(?s)fail fsck: .*badEmail"):
                    self.fetch(sha, blobless=blobless)


class TestSubmoduleUpdate(_ForkFixture, unittest.TestCase):
    """A series that moves an existing submodule to another commit of its
    repository, through the push, the checks after it, the rebuild of a
    reviewed mbox and the removal of the debug commits."""

    def setUp(self):
        super().setUp()
        root = self.root
        lib = init_repo(root / "lib-work")
        self.old = commit_files(lib, {"lib.c": "1\n"})
        self.mid = commit_files(lib, {"lib.c": "2\n"})
        self.new = commit_files(lib, {"lib.c": "3\n"})
        for name in ("example/lib", "other/lib"):
            bare = root / f"{name}.git"
            bare.parent.mkdir(parents=True, exist_ok=True)
            git(root, "init", "-q", "--bare", "-b", "main", str(bare))
        git(lib, "push", "-q", str(root / "example/lib.git"), "HEAD:refs/heads/main")
        # A commit of another repository (a fork of the library, say).
        self.stray = commit_files(lib, {"lib.c": "evil\n"})
        git(lib, "push", "-q", str(root / "other/lib.git"), "HEAD:refs/heads/main")
        up = root / "up-work"
        (up / ".gitmodules").write_text('[submodule "lib"]\n\tpath = vendor/lib\n'
                                        "\turl = https://github.com/example/lib.git\n")
        git(up, "add", ".gitmodules")
        git(up, "update-index", "--add", "--cacheinfo", f"160000,{self.old},vendor/lib")
        git(up, "commit", "-q", "-m", "vendor the library")
        self.base = git(up, "rev-parse", "HEAD")
        for name in ("example/proj", FORK):
            git(up, "push", "-q", "-f", str(root / f"{name}.git"), "HEAD:refs/heads/main",
                "HEAD:refs/heads/riscv64-dev")
        self.record["upstream"]["base_sha"] = self.record["fork"]["head_sha"] = self.base
        self.task["expected_head"] = self.base
        self.task["allowed_paths"].append("vendor/lib")

    def bump(self, commit, *, path="vendor/lib", debug=False):
        """The series that moves ``path`` to ``commit`` (then a ``{debug}``
        commit and a change of ``src/a.c``, with ``debug``): its mbox,
        bundle and head."""
        git(self.agent, "fetch", "-q", "origin")
        git(self.agent, "reset", "-q", "--hard", self.base)
        git(self.agent, "update-index", "--add", "--cacheinfo", f"160000,{commit},{path}")
        git(self.agent, "commit", "-q", "-m", "BLD: move the library to riscv64 binaries")
        if debug:
            commit_files(self.agent, {WORKFLOW: "on: [push]\njobs: {fork: {}}\n"},
                         msg="{debug} run the fork CI")
            commit_files(self.agent, {"src/a.c": "int a = 1;\n"}, msg="BLD: use the library")
        head = git(self.agent, "rev-parse", "HEAD").strip()
        mbox = git(self.agent, "format-patch", "--stdout", self.base).encode() + b"\n"
        bundle = self.root / f"series-{head[:8]}.bundle"
        git(self.agent, "bundle", "create", "-q", str(bundle), f"{self.base}..HEAD")
        return mbox, bundle, head

    def test_an_existing_submodule_moves_to_a_commit_of_its_repository(self):
        from scripts import worker_gate
        for commit in (self.new, self.mid):  # a branch tip, then its history
            with self.subTest(commit=commit):
                mbox, bundle, head = self.bump(commit)
                self.assertIn(f"+Subproject commit {commit}".encode(), mbox)
                self.assertEqual(worker_gate._patch_paths(mbox.decode()), ["vendor/lib"])
                _prepared, outcome = self.push_series(
                    self.proposal(head, mbox, changed_files=["vendor/lib"]), mbox, bundle)
                self.assertEqual(outcome["status"], "pushed")
                self.assertEqual(outcome["check"],
                                 {"status": "accepted", "changed_files": ["vendor/lib"]})
                tree = git(self.fork_bare, "ls-tree", outcome["head"], "vendor/lib")
                self.assertEqual(tree.split()[:3], ["160000", "commit", commit])
                git(self.fork_bare, "update-ref", "refs/heads/riscv64-dev", self.base)

    def test_a_history_with_a_bad_time_zone_is_read(self):
        """The commits-only fetch of the default branch reads ancestry only:
        a commit of that history with a malformed time zone does not make
        the repository unreadable, filtered fetch (a promisor pack) or not."""
        lib = self.root / "example/lib.git"
        tree = git(lib, "rev-parse", f"{self.new}^{{tree}}")
        parent = self.new
        for ident in ("A <a@example.com> 1200000000 +05030", "A <a@example.com> 1200000001 +0000"):
            raw = f"tree {tree}\nparent {parent}\nauthor {ident}\ncommitter {ident}\n\nx\n"
            parent = subprocess.run(["git", "-C", str(lib), "hash-object", "-t", "commit",
                                     "--literally", "-w", "--stdin"], input=raw.encode(),
                                    check=True, capture_output=True).stdout.decode().strip()
        git(lib, "update-ref", "refs/heads/main", parent)
        fork_push.TEST_EXTRA_CONFIG[:] += ["-c", "uploadpack.allowFilter=true"]
        mbox, bundle, head = self.bump(self.new)
        _prepared, outcome = self.push_series(
            self.proposal(head, mbox, changed_files=["vendor/lib"]), mbox, bundle)
        self.assertEqual(outcome["check"], {"status": "accepted", "changed_files": ["vendor/lib"]})

    def test_a_commit_from_another_repository_is_refused(self):
        mbox, bundle, head = self.bump(self.stray)
        _prepared, outcome = self.push_series(
            self.proposal(head, mbox, changed_files=["vendor/lib"]), mbox, bundle)
        self.assertEqual((outcome["status"], outcome["check"]["stage"]), ("pushed", "scope"))
        self.assertIn("is not on a branch or tag of example/lib", outcome["check"]["reason"])

    def test_every_commit_of_the_series_is_read(self):
        """A commit of another repository in an intermediate commit is
        refused, though the head moves the submodule to a good one."""
        git(self.agent, "fetch", "-q", "origin")
        git(self.agent, "reset", "-q", "--hard", self.base)
        for commit in (self.stray, self.new):
            git(self.agent, "update-index", "--cacheinfo", f"160000,{commit},vendor/lib")
            git(self.agent, "commit", "-q", "-m", "BLD: move the library")
        head = git(self.agent, "rev-parse", "HEAD").strip()
        mbox = git(self.agent, "format-patch", "--stdout", self.base).encode() + b"\n"
        bundle = self.root / "series-intermediate.bundle"
        git(self.agent, "bundle", "create", "-q", str(bundle), f"{self.base}..HEAD")
        _prepared, outcome = self.push_series(
            self.proposal(head, mbox, changed_files=["vendor/lib"]), mbox, bundle)
        self.assertEqual((outcome["status"], outcome["check"]["stage"]), ("pushed", "scope"))
        self.assertIn(f"commit {self.stray} is not on a branch", outcome["check"]["reason"])

    def test_a_new_submodule_is_refused(self):
        self.task["allowed_paths"].append("vendor/other")
        mbox, bundle, head = self.bump(self.new, path="vendor/other")
        _prepared, outcome = self.push_series(
            self.proposal(head, mbox, changed_files=["vendor/other"]), mbox, bundle)
        self.assertEqual((outcome["status"], outcome["check"]["stage"]), ("pushed", "scope"))
        self.assertIn("adding, removing or retyping a submodule", outcome["check"]["reason"])

    def test_the_series_rebuilds_from_its_mbox_and_without_its_debug_commits(self):
        from pipeline import handoff
        mbox, bundle, head = self.bump(self.new, debug=True)
        _prepared, outcome = self.push_series(
            self.proposal(head, mbox, changed_files=["vendor/lib", WORKFLOW, "src/a.c"]),
            mbox, bundle)
        self.assertEqual(outcome["check"]["status"], "accepted", outcome["check"])
        work = self.work()
        rebuilt = fork_push.rebuild(work, fork=FORK, upstream="example/proj",
                                    expected_head=self.base, base_sha=self.base, mbox=mbox,
                                    operation="append")
        self.assertEqual(git(work, "rev-parse", f"{rebuilt}^{{tree}}"),
                         git(self.current, "rev-parse", f"{head}^{{tree}}"))
        clean, removed = handoff.rebuild_without_debug(self.current, base=self.base, head=head)
        self.assertEqual(len(removed), 1)
        self.assertEqual(git(self.current, "ls-tree", clean, "vendor/lib").split()[:3],
                         ["160000", "commit", self.new])


if __name__ == "__main__":
    unittest.main()
