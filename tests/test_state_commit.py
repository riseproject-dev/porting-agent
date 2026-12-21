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

    def state_commit(self, record=None, *, on=None):
        """A state commit of ``self.pub`` on its ``HEAD`` (or ``on``), as the
        tick makes it."""
        parent = on or git(self.pub, "rev-parse", "HEAD")
        return state_commit.build(self.pub, parent, {self.path: record or self.rec}, "state: update")

    def land_downstream(self, files):
        git(self.other, "pull", "-q", "origin", "main")
        commit_files(self.other, files, msg="downstream")
        git(self.other, "push", "-q", "origin", "HEAD:main")

    def test_read_only_refuses(self):
        with self.assertRaises(state_commit.PublishError):
            state_commit.push(self.pub, self.state_commit(), policy(read_only=True))

    def test_fast_forward_pushes_the_commit_itself(self):
        sha = self.state_commit()
        self.assertEqual(state_commit.push(self.pub, sha, self.p), sha)
        self.assertEqual(git(self.origin, "rev-parse", "main"), sha)

    def test_race_replays_on_new_tip_without_reverting(self):
        # A downstream commit lands while the tick runs.
        sha = self.state_commit()
        self.land_downstream({"docs/packages/x.yaml": "v\n"})
        landed = state_commit.push(self.pub, sha, self.p)
        self.assertNotEqual(landed, sha)
        self.assertEqual(git(self.origin, "rev-parse", "main"), landed)
        files = git(self.origin, "ls-tree", "-r", "--name-only", landed).split("\n")
        self.assertIn("docs/packages/x.yaml", files)  # downstream commit preserved
        self.assertIn(self.path, files)
        fmt = "%an %ae %cn %ce %B"
        self.assertEqual(git(self.pub, "log", "-1", f"--format={fmt}", landed),
                         git(self.pub, "log", "-1", f"--format={fmt}", sha))

    def test_a_tip_that_moved_the_state_is_refused(self):
        sha = self.state_commit()
        other = dict(self.rec, contribution_id="example--proj/13")
        from pipeline.common import canonical_json
        self.land_downstream({state.record_path("contributions", other): canonical_json(other)})
        tip = git(self.origin, "rev-parse", "main")
        with self.assertRaisesRegex(state_commit.PublishError, "state on main changed"):
            state_commit.push(self.pub, sha, self.p)
        self.assertEqual(git(self.origin, "rev-parse", "main"), tip)

    def test_main_that_keeps_moving_gives_up(self):
        sha = self.state_commit()
        real, pushes = state_commit._git, []

        def racing(repo, *args, **kw):
            if args[0] == "push":
                pushes.append(args)
                self.land_downstream({f"docs/x{len(pushes)}.yaml": "v\n"})
            return real(repo, *args, **kw)

        with mock.patch.object(state_commit, "_git", racing), \
                self.assertRaisesRegex(state_commit.PublishError, "kept moving"):
            state_commit.push(self.pub, sha, self.p)
        self.assertEqual(len(pushes), state_commit.MAX_ATTEMPTS)

    def test_failed_fetch_is_sent_again(self):
        """GitHub refusing or dropping one fetch of the tip does not fail the
        publication: the fetch is sent again after a delay."""
        sha = self.state_commit()
        self.land_downstream({"docs/x.yaml": "v\n"})
        real, fetches = state_commit._git, []

        def flaky(repo, *args, **kw):
            if args[0] == "fetch":
                fetches.append(args)
                if len(fetches) == 1:
                    return real(repo, "fetch", "--quiet", "no-such-remote", "main", check=False)
            return real(repo, *args, **kw)

        with mock.patch.object(state_commit, "_git", flaky), mock.patch.object(state_commit.time, "sleep") as sleep:
            landed = state_commit.push(self.pub, sha, self.p)
        self.assertEqual(git(self.origin, "rev-parse", "main"), landed)
        self.assertEqual(len(fetches), 2)
        sleep.assert_called_once_with(state_commit.FETCH_BACKOFF[0])

    def test_a_push_that_fails_otherwise_names_the_git_error(self):
        with self.assertRaisesRegex(state_commit.PublishError, "push failed: .*no-such-remote"):
            state_commit.push(self.pub, self.state_commit(), self.p, remote="no-such-remote")

    def test_refuses_an_invalid_replay(self):
        sha = self.state_commit(dict(self.rec, phase="bogus"))
        self.land_downstream({"docs/x.yaml": "v\n"})
        with self.assertRaisesRegex(state_commit.PublishError, "validation"):
            state_commit.push(self.pub, sha, self.p)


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
