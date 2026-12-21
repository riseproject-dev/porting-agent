# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Section 21: state-only push with a concurrent downstream commit."""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pipeline import state, state_commit
from tests.helpers import commit_files, contribution, git, init_repo, policy


class TestStateCommit(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.origin = root / "origin.git"
        git(root, "init", "-q", "--bare", "-b", "main", str(self.origin))
        self.other = init_repo(root / "other")
        commit_files(self.other, {"README.md": "x\n"})
        git(self.other, "remote", "add", "origin", str(self.origin))
        git(self.other, "push", "-q", "origin", "HEAD:main")
        self.pub = root / "pub"
        git(root, "clone", "-q", str(self.origin), str(self.pub))
        # CI runners have no global identity; the reconcile job sets one with
        # ci_scripts/git-identity.sh before state_commit runs.
        git(self.pub, "config", "user.name", "T")
        git(self.pub, "config", "user.email", "t@example.com")
        self.rec = contribution()
        self.path = state.record_path("contributions", self.rec)
        self.p = policy(read_only=False)

    def tearDown(self):
        self.tmp.cleanup()

    def test_read_only_refuses(self):
        with self.assertRaises(state_commit.PublishError):
            state_commit.publish(self.pub, remote="origin", branch="main",
                                 records_for=lambda tip: {self.path: self.rec},
                                 message="state", policy=policy(read_only=True))

    def test_race_rebuilds_on_new_tip_without_reverting(self):
        # A downstream commit lands between our fetch and push.
        calls = []

        def records_for(tip):
            calls.append(tip)
            if len(calls) == 1:
                commit_files(self.other, {"docs/packages/x.yaml": "v\n"}, msg="downstream")
                git(self.other, "push", "-q", "origin", "HEAD:main")
            return {self.path: self.rec}

        sha = state_commit.publish(self.pub, remote="origin", branch="main", records_for=records_for,
                                   message="state: update", policy=self.p, recheck=lambda tip: True)
        self.assertEqual(len(calls), 2)
        files = git(self.origin, "ls-tree", "-r", "--name-only", sha).split("\n")
        self.assertIn("docs/packages/x.yaml", files)  # downstream commit preserved
        self.assertIn(self.path, files)
        self.assertEqual(git(self.origin, "rev-parse", "main"), sha)

    def test_records_the_tip_holds_already_publish_nothing(self):
        """The commit of the launched runs re-reads every record the tick
        wrote: when none took a run id, no empty commit is pushed."""
        publish = lambda: state_commit.publish(  # noqa: E731
            self.pub, remote="origin", branch="main", records_for=lambda tip: {self.path: self.rec},
            message="state", policy=self.p)
        sha = publish()
        self.assertEqual(git(self.origin, "rev-parse", "main"), sha)
        self.assertIsNone(publish())
        self.assertEqual(git(self.origin, "rev-parse", "main"), sha)

    def test_failed_fetch_is_sent_again(self):
        """GitHub refusing or dropping one fetch of the tip does not fail the
        publication: the fetch is sent again after a delay."""
        real, fetches = state_commit._git, []

        def flaky(repo, *args, **kw):
            if args[0] == "fetch":
                fetches.append(args)
                if len(fetches) == 1:
                    return real(repo, "fetch", "--quiet", "no-such-remote", "main", check=False)
            return real(repo, *args, **kw)

        with mock.patch.object(state_commit, "_git", flaky), mock.patch.object(state_commit.time, "sleep") as sleep:
            sha = state_commit.publish(self.pub, remote="origin", branch="main",
                                       records_for=lambda tip: {self.path: self.rec},
                                       message="state", policy=self.p)
        self.assertEqual(git(self.origin, "rev-parse", "main"), sha)
        self.assertEqual(len(fetches), 2)
        sleep.assert_called_once_with(state_commit.FETCH_BACKOFF[0])

    def test_fetch_failing_every_time_names_the_git_error(self):
        with mock.patch.object(state_commit.time, "sleep") as sleep, \
                self.assertRaisesRegex(state_commit.PublishError, "fetch of main failed: .*no-such-remote"):
            state_commit.publish(self.pub, remote="no-such-remote", branch="main",
                                 records_for=lambda tip: {self.path: self.rec},
                                 message="state", policy=self.p)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], list(state_commit.FETCH_BACKOFF))

    def test_recheck_failure_defers(self):
        with self.assertRaises(state_commit.PublishError):
            state_commit.publish(self.pub, remote="origin", branch="main",
                                 records_for=lambda tip: {self.path: self.rec}, message="s",
                                 policy=self.p, recheck=lambda tip: False)

    def test_refuses_non_state_and_invalid(self):
        with self.assertRaises(state_commit.PublishError):
            state_commit.publish(self.pub, remote="origin", branch="main",
                                 records_for=lambda tip: {".github/workflows/x.yml": {}}, message="s",
                                 policy=self.p)
        with self.assertRaises(state_commit.PublishError):
            state_commit.publish(self.pub, remote="origin", branch="main",
                                 records_for=lambda tip: {self.path: dict(self.rec, phase="bogus")},
                                 message="s", policy=self.p)


if __name__ == "__main__":
    unittest.main()


class TestRecordsFromCheckout(unittest.TestCase):
    def test_changed_state_files_only(self):
        with tempfile.TemporaryDirectory() as d:
            repo = init_repo(Path(d) / "r")
            rec = contribution()
            path = state.record_path("contributions", rec)
            commit_files(repo, {"README.md": "x\n"})
            from pipeline.common import canonical_json
            (repo / path).parent.mkdir(parents=True)
            (repo / path).write_text(canonical_json(rec))
            (repo / "README.md").write_text("changed\n")    # outside state: ignored
            got = state_commit.records_from_checkout(repo, "HEAD")
            self.assertEqual(list(got), [path])
            git(repo, "add", path)
            git(repo, "commit", "-q", "-m", "s")
            (repo / path).unlink()
            with self.assertRaises(state_commit.PublishError):
                state_commit.records_from_checkout(repo, "HEAD")
