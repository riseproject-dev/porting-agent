# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The state commit of a tick and its push (``pipeline.commit``), the check
that the state of the checkout is the state of ``origin/main``
(``pipeline.tick.durable``), and the projections of the committed state
(``pipeline.steps.projections``)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pipeline import collect, commit, state, tick
from pipeline.common import canonical_json
from pipeline.steps import projections
from tests.helpers import commit_files, contribution, git, init_repo, policy


class Api:
    def __init__(self, responses: dict[str, object]):
        self.responses = responses
        self.calls: list[str] = []

    def get(self, path):
        self.calls.append(path)
        value = self.responses.get(path)
        if isinstance(value, Exception):
            raise value
        if value is None:
            raise collect.CollectError(f"GET {path}: HTTP 404", status=404)
        return value


class CommitCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.origin = root / "origin.git"
        git(root, "init", "-q", "--bare", "-b", "main", str(self.origin))
        self.repo = init_repo(root / "control")
        self.base = commit_files(self.repo, {"README.md": "x\n"})
        git(self.repo, "remote", "add", "origin", str(self.origin))
        git(self.repo, "push", "-q", "origin", "HEAD:main")
        # Without APP_SLUG the state commit takes git's configured identity,
        # which a CI runner has none of.
        git(self.repo, "config", "user.name", "T")
        git(self.repo, "config", "user.email", "t@example.com")
        self.rec = contribution()
        self.path = state.record_path("contributions", self.rec)
        self.policy = policy(read_only=False)
        self.author = {"GIT_AUTHOR_NAME": "app[bot]", "GIT_AUTHOR_EMAIL": "1+app[bot]@x",
                       "GIT_COMMITTER_NAME": "app[bot]", "GIT_COMMITTER_EMAIL": "1+app[bot]@x"}

    def write_state(self):
        target = self.repo / self.path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(canonical_json(self.rec))


class TestCommit(CommitCase):
    def test_the_state_the_tick_wrote_is_one_commit_on_head(self):
        self.write_state()
        sha = commit.commit(self.repo, self.policy, "porting-agent: reconcile state (local tick)",
                            self.author)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), sha)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD^"), self.base)
        self.assertEqual(git(self.repo, "log", "-1", "--format=%an %cn %s"),
                         "app[bot] app[bot] porting-agent: reconcile state (local tick)")
        self.assertEqual(git(self.repo, "diff-tree", "--no-commit-id", "--name-only", "-r", sha),
                         self.path)
        # The index and the working tree are the commit.
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")

    def test_a_tick_that_changed_nothing_commits_nothing(self):
        self.assertIsNone(commit.commit(self.repo, self.policy, "m", self.author))
        self.write_state()
        commit.commit(self.repo, self.policy, "m", self.author)
        head = git(self.repo, "rev-parse", "HEAD")
        self.assertIsNone(commit.commit(self.repo, self.policy, "m", self.author))
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), head)

    def test_a_read_only_policy_commits_nothing(self):
        self.write_state()
        with self.assertRaises(commit.CommitError):
            commit.commit(self.repo, policy(read_only=True), "m", self.author)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.base)

    def test_state_that_fails_validation_is_not_committed(self):
        self.write_state()
        report = mock.Mock(ok=False, problems=["bad"])
        with mock.patch("pipeline.commit.state.validate_state_diff", return_value=report):
            with self.assertRaises(commit.CommitError):
                commit.commit(self.repo, self.policy, "m", self.author)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.base)

    def test_the_push_fast_forwards_main(self):
        self.write_state()
        sha = commit.commit(self.repo, self.policy, "m", self.author)
        self.assertEqual(commit.push(self.repo, self.policy), sha)
        self.assertEqual(git(self.origin, "rev-parse", "main"), sha)
        self.assertEqual(collect.WRITES[-1]["method"], "PUSH")

    def land_on_main(self, files):
        other = init_repo(Path(self.tmp.name) / "other")
        git(other, "remote", "add", "origin", str(self.origin))
        git(other, "fetch", "-q", "origin")
        git(other, "reset", "-q", "--hard", "origin/main")
        commit_files(other, files)
        git(other, "push", "-q", "origin", "HEAD:main")
        return git(other, "rev-parse", "HEAD")

    def test_a_push_after_main_moved_is_replayed_on_its_tip(self):
        tip = self.land_on_main({"docs/x.md": "y\n"})
        self.write_state()
        sha = commit.commit(self.repo, self.policy, "m", self.author)
        landed = commit.push(self.repo, self.policy)
        self.assertNotEqual(landed, sha)
        self.assertEqual(git(self.origin, "rev-parse", "main"), landed)
        self.assertEqual(git(self.origin, "rev-parse", f"{landed}^"), tip)
        self.assertEqual(git(self.origin, "show", f"{landed}:docs/x.md"), "y")
        # The checkout follows the commit that landed.
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), landed)
        self.assertEqual((self.repo / "docs/x.md").read_text(), "y\n")
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")

    def test_a_push_after_the_state_on_main_moved_drops_the_commit(self):
        tip = self.land_on_main({".state/contributions/other.json": "{}\n"})
        self.write_state()
        commit.commit(self.repo, self.policy, "m", self.author)
        with self.assertRaisesRegex(commit.CommitError,
                                    "state on main changed .*dropped, the checkout moved"):
            commit.push(self.repo, self.policy)
        self.assertEqual(git(self.origin, "rev-parse", "main"), tip)
        # The checkout is main: the next tick computes the state from it.
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), tip)
        self.assertFalse((self.repo / self.path).exists())
        self.assertTrue((self.repo / ".state/contributions/other.json").exists())
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")

    def test_a_change_in_the_way_keeps_the_checkout(self):
        self.land_on_main({"docs/x.md": "y\n"})
        self.write_state()
        sha = commit.commit(self.repo, self.policy, "m", self.author)
        (self.repo / "docs").mkdir()
        (self.repo / "docs/x.md").write_text("mine\n")
        landed = commit.push(self.repo, self.policy)
        self.assertEqual(git(self.origin, "rev-parse", "main"), landed)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), sha)
        self.assertEqual((self.repo / "docs/x.md").read_text(), "mine\n")

    def test_a_checkout_on_another_commit_does_not_move(self):
        tip = self.land_on_main({".state/contributions/other.json": "{}\n"})
        self.write_state()
        sha = commit.commit(self.repo, self.policy, "m", self.author)
        mine = commit_files(self.repo, {"notes.md": "n\n"})
        with self.assertRaisesRegex(commit.CommitError, "dropped, and the next tick"):
            commit.push(self.repo, self.policy, sha)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), mine)
        self.assertEqual(git(self.origin, "rev-parse", "main"), tip)

    def test_a_dry_run_does_not_push(self):
        self.write_state()
        commit.commit(self.repo, self.policy, "m", self.author)
        collect.configure(dry_run=True)
        self.addCleanup(collect.configure)
        with self.assertRaises(collect.DryRun):
            commit.push(self.repo, self.policy)
        self.assertEqual(git(self.origin, "rev-parse", "main"), self.base)

    def test_the_identity_is_the_bot_user_of_the_app(self):
        api = Api({"/users/app%5Bbot%5D": {"id": 7}})
        self.assertEqual(commit.identity(api, {"APP_SLUG": "app"})["GIT_AUTHOR_EMAIL"],
                         "7+app[bot]@users.noreply.github.com")
        self.assertEqual(commit.identity(api, {}), {})
        with self.assertRaises(commit.CommitError):
            commit.identity(Api({"/users/app%5Bbot%5D": {}}), {"APP_SLUG": "app"})


class TestDurable(CommitCase):
    def api(self, tree_sha):
        tip = f"/repos/{tick.CONTROL_REPO}/commits/main"
        return Api({tip: {"commit": {"tree": {"sha": "root"}}},
                    f"/repos/{tick.CONTROL_REPO}/git/trees/root":
                        {"tree": [{"path": ".state", "sha": tree_sha}]}})

    def test_the_state_of_origin_main_is_durable(self):
        self.write_state()
        commit.commit(self.repo, self.policy, "m", self.author)
        local = git(self.repo, "rev-parse", "HEAD:.state")
        self.assertTrue(tick.durable(self.api(local), self.repo))
        # A state commit that is not pushed yet is not.
        self.assertFalse(tick.durable(self.api("0" * 40), self.repo))

    def test_written_state_or_a_failed_read_is_not_durable(self):
        self.write_state()
        commit.commit(self.repo, self.policy, "m", self.author)
        local = git(self.repo, "rev-parse", "HEAD:.state")
        (self.repo / self.path).write_text(canonical_json(dict(self.rec, revision=9)))
        self.assertFalse(tick.durable(self.api(local), self.repo))
        git(self.repo, "checkout", "-q", "--", ".state")
        self.assertFalse(tick.durable(Api({}), self.repo))

    def test_a_checkout_without_state_is_not_durable(self):
        self.assertFalse(tick.durable(self.api("x"), self.repo))


class TestTheTickCommits(CommitCase):
    """An online tick, with GitHub and the reconciliation replaced: it
    projects the durable state, launches the tasks it selects, commits its
    state and pushes it only with ``--push``."""

    def run_tick(self, durable, **options):
        from types import SimpleNamespace

        from pipeline.options import TickOptions
        self.addCleanup(collect.configure)
        self.write_state()
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "state")
        git(self.repo, "push", "-q", "origin", "HEAD:main")
        self.head = git(self.repo, "rev-parse", "HEAD")
        changed = dict(self.rec, revision=self.rec["revision"] + 1)
        launches = [{"contribution_id": self.rec["contribution_id"], "task_id": "t-1"}]
        output = SimpleNamespace(staged=[("contributions", changed)], failures=[],
                                 report={"task_launches": launches if durable else []})
        report = Path(self.tmp.name) / "report.json"
        with mock.patch.dict("os.environ", {"GH_TOKEN": "t"}), \
                mock.patch("pipeline.tick.load_policy", return_value=self.policy), \
                mock.patch("pipeline.tick.durable", return_value=durable), \
                mock.patch("pipeline.tick.projections.project",
                           return_value={"issue_status": {"receipts": []}}) as project, \
                mock.patch("pipeline.tick.inventory.collect_publications", return_value=set()), \
                mock.patch("pipeline.issue_status.labeled_issues", return_value={}), \
                mock.patch("pipeline.issue_status.read_repository", return_value=None), \
                mock.patch("pipeline.issue_status.read_board_item", return_value=None), \
                mock.patch("pipeline.observe_ci.read_ahead"), \
                mock.patch("pipeline.conversation.read"), \
                mock.patch("pipeline.collect.tracking_issues", return_value={}), \
                mock.patch("pipeline.collect.command_comments", return_value=[]), \
                mock.patch("pipeline.collect.upstream_snapshots", return_value={}), \
                mock.patch("pipeline.collect.label_acceptances", return_value={}), \
                mock.patch("pipeline.collect.task_runs", return_value=[]), \
                mock.patch("pipeline.tick.task_run_readings", return_value={}), \
                mock.patch("pipeline.tick.tick", return_value=output) as reconcile, \
                mock.patch("pipeline.tick.launch.launch_all",
                           return_value=([{"contribution_id": self.rec["contribution_id"],
                                           "task_id": "t-1", "run_id": 5}], [])) as launch, \
                mock.patch("pipeline.tick.projections.recovered_plan_comments",
                           return_value=[]):
            code = tick.run(TickOptions(root=str(self.repo), report=str(report), **options))
        self.project, self.reconcile, self.launch = project, reconcile, launch
        return code, json.loads(report.read_text())

    def test_a_durable_tick_projects_launches_and_commits(self):
        code, report = self.run_tick(True)
        self.assertEqual(code, 0)
        self.project.assert_called_once()
        self.assertTrue(self.reconcile.call_args.kwargs["durable"])
        self.launch.assert_called_once()
        self.assertEqual(report["launched"][0]["run_id"], 5)
        self.assertEqual(report["state_commit"], git(self.repo, "rev-parse", "HEAD"))
        self.assertEqual(git(self.repo, "rev-parse", "HEAD^"), self.head)
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        # Without --push, origin/main is not moved.
        self.assertEqual(git(self.origin, "rev-parse", "main"), self.head)

    def test_a_tick_on_state_that_is_not_pushed_projects_and_launches_nothing(self):
        code, report = self.run_tick(False, push=True)
        self.assertEqual(code, 0)
        self.project.assert_not_called()
        self.assertEqual(self.launch.call_args.args[1], [])
        self.assertFalse(self.reconcile.call_args.kwargs["durable"])
        self.assertTrue(report["pushed"])
        self.assertEqual(git(self.origin, "rev-parse", "main"), report["state_commit"])

    def test_a_dry_run_commits_nothing(self):
        code, report = self.run_tick(True, dry_run=True)
        self.assertEqual(code, 0)
        self.assertNotIn("state_commit", report)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.head)


class TestProjections(unittest.TestCase):
    def test_a_failed_projection_never_stops_the_others(self):
        with mock.patch("pipeline.command_reactions.publish", side_effect=RuntimeError("down")), \
                mock.patch("pipeline.status_ledger.publish", return_value=[{"status": "created"}]), \
                mock.patch("pipeline.issue_status.project", side_effect=collect.DryRun("POST x")), \
                mock.patch("pipeline.command_feedback.publish", return_value=[]):
            out = projections.project(
                Path("."), contribution(), mock.Mock(token="t"), None, None, None)
        self.assertEqual(list(out), ["command_reactions", "status_ledger", "issue_status",
                                     "command_feedback"])
        self.assertEqual(out["command_reactions"], {"failed": "RuntimeError: down"})
        self.assertEqual(out["status_ledger"], {"receipts": [{"status": "created"}]})
        self.assertEqual(out["issue_status"], {"dry_run": "POST x"})

    def test_the_plan_comment_of_a_recovered_planning_result_is_posted(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp) / "11"
            run.mkdir()
            for name in ("plan", "proposal", "task", "result"):
                (run / f"{name}.json").write_text(json.dumps({"name": name}))
            other = Path(tmp) / "12"
            other.mkdir()
            (run / "recovered-planning").write_text("")
            with mock.patch("scripts.plan_comment.publish", return_value={"status": "published"}) as post:
                self.assertEqual(projections.recovered_plan_comments(Path(tmp), "t"),
                                 [{"status": "published"}])
            plan, proposal, task, result, token, _, author = post.call_args.args
            self.assertEqual((plan, task, token, author),
                             ({"name": "plan"}, {"name": "task"}, "t", "riseproject-dev[bot]"))
            with mock.patch("scripts.plan_comment.publish", side_effect=collect.DryRun("POST c")):
                self.assertEqual(projections.recovered_plan_comments(Path(tmp), "t"),
                                 [{"run": "11", "dry_run": "POST c"}])
        self.assertEqual(projections.recovered_plan_comments(None, "t"), [])


if __name__ == "__main__":
    unittest.main()
