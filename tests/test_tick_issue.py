# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The tick of one tracking issue (``tick.tick_issue``): one thread does
everything, GitHub is read first and once, what it said is saved, and the
thread pool around it isolates one issue from the others."""

from __future__ import annotations

import contextlib
import io
import json
import re
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from pipeline import collect, effects, github_status, issue_status, state
from pipeline import tick as tick_module
from pipeline.common import CONTROL_REPO, canonical_json
from pipeline.options import TickOptions
from pipeline.steps import launch
from tests.helpers import OWNER, SHA_A, contribution, policy
from tests.test_collect_read_errors import Response, Session

NOW = datetime(2026, 11, 23, 9, 0, tzinfo=timezone.utc)
POLICY = policy(read_only=False)
UPSTREAM_PR = {"id": 9, "number": 4, "url": "https://github.com/example/proj/pull/4",
               "head_repository_id": 2, "head_ref": "riscv64", "head_sha": SHA_A,
               "base_ref": "main", "registered_by": dict(OWNER)}
STATES = {
    "development.waiting_ci": {"activity": "waiting_ci"},
    "development.fix_needed": {"activity": "fix_needed"},
    "handoff.waiting_upstream_pr": {"phase": "handoff", "activity": "waiting_upstream_pr",
                                    "pending_human_action": {
                                        "kind": "open_upstream_pr", "requested_at": NOW.isoformat(),
                                        "reminded_at": None, "escalated_at": None,
                                        "counter": None}},
    "upstream_review.waiting_ci_or_review": {
        "phase": "upstream_review", "activity": "waiting_ci_or_review",
        "upstream_pr": UPSTREAM_PR},
    "release_wait.idle": {"phase": "release_wait", "activity": "idle", "upstream_pr": UPSTREAM_PR,
                          "merge": {"merge_sha": SHA_A, "merged_at": "2026-11-01T00:00:00Z",
                                    "target_ref": "main", "evidence_id": "merge-1"}},
}


class GitHub:
    """A GitHub on which nothing happens. ``urls`` are the reads it got."""

    def __init__(self, stars=0):
        self.urls: list[str] = []
        self.stars = stars
        self.lock = threading.Lock()
        self.fail: set[str] = set()

    def respond(self, url, **_kwargs):
        with self.lock:
            self.urls.append(url)
        if any(part in url for part in self.fail):
            return Response(body=b"{}", status=502)
        path = url.removeprefix("https://api.github.com").partition("?")[0]
        repo = {"id": 2, "full_name": "/".join(path.split("/")[2:4]), "default_branch": "main",
                "owner": {"login": "o"}, "stargazers_count": self.stars, "fork": True}
        if path == f"/repos/{CONTROL_REPO}/issues/12":
            value = {"id": 5000, "number": 12, "state": "open", "title": "t", "body": "b\u2014",
                     "labels": [], "reactions": {"total_count": self.stars}, "user": {"id": 1, "login": "u",
                                                                    "type": "User"}}
        elif re.fullmatch(r"/repos/[^/]+/[^/]+", path):
            value = repo
        elif re.search(r"/pulls/\d+$", path):
            number = int(path.rsplit("/", 1)[1])
            value = {"id": 9, "number": number, "state": "open", "body": "", "user": {"id": 1},
                     "head": {"ref": "riscv64-dev", "sha": SHA_A, "repo": repo},
                     "base": {"ref": "main", "repo": repo}}
        elif "/branches/" in path:
            value = {"name": path.rsplit("/", 1)[1], "commit": {
                "sha": SHA_A, "commit": {"tree": {"sha": "f" * 40}}, "parents": []}}
        elif path.endswith("/actions/runs"):
            value = {"workflow_runs": []}
        elif path.endswith("/check-runs"):
            value = {"check_runs": []}
        else:
            value = []
        return Response(body=json.dumps(value).encode())


class IssueCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(collect.configure)
        self.root = Path(self.tmp.name)
        self.github = GitHub()
        self.item = {"issue_id": "i", "id": "p", "status": "In Development"}
        patch = mock.patch("pipeline.issue_status.read_board_item",
                           side_effect=lambda _api, _number: self.board_item())
        self.board_reads = patch.start()
        self.addCleanup(patch.stop)

    def board_item(self):
        if isinstance(self.item, Exception):
            raise self.item
        return self.item

    def record(self, **fields):
        return contribution(**{"plan_evidence_id": "plan-1", "scope_paths": ["a"],
                               "scope_coverage_complete": True,
                               "updated_at": NOW.isoformat(), **fields})

    def tick_of(self, *records, **fields) -> tick_module.Tick:
        for record in records:
            path = self.root / state.record_path("contributions", record)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(canonical_json(record))
        snaps = tick_module.by_issue(tick_module.Snapshot(
            {r["contribution_id"]: r for r in records}, {}, {}, {}, self.root))
        return tick_module.Tick(**{
            "options": TickOptions(), "policy": POLICY, "root": self.root, "now": NOW,
            "dry_run": False, "snapshots": snaps, "scratch": self.root / "scratch",
            "api": collect.Api("t", session=Session(self.github.respond)),
            "mint": self.fail, **fields})

    def saved(self) -> dict:
        return json.loads((self.root / ".state/github/issue-12.json").read_text())


class TestOneRead(IssueCase):
    def test_github_is_read_first_and_not_again(self):
        """In every state that is observed, the reconciliation asks for
        nothing the first step did not read."""
        for name, fields in STATES.items():
            with self.subTest(state=name):
                self.github = GitHub()
                before = []

                def reconcile(*args, **kwargs):
                    before.append(len(self.github.urls))
                    return real(*args, **kwargs)
                real = tick_module.tick
                t = self.tick_of(self.record(**fields))
                with mock.patch("pipeline.tick.tick", side_effect=reconcile), \
                        mock.patch.object(effects, "run", return_value={}), \
                        contextlib.redirect_stderr(io.StringIO()):
                    report = tick_module.tick_issue(t, 12)
                self.assertNotIn("skipped_contributions", report)
                self.assertNotIn("processing_errors", report)
                self.assertGreater(before[0], 0)
                self.assertEqual(self.github.urls[before[0]:], [])
                self.assertEqual(len(self.github.urls), len(set(self.github.urls)))
                self.assertIn(".state/github/issue-12.json", report["written"])

    def test_the_saved_status_changes_only_when_github_does(self):
        record = self.record(activity="waiting_ci")
        with mock.patch.object(effects, "run", return_value={}), \
                contextlib.redirect_stderr(io.StringIO()):
            tick_module.tick_issue(self.tick_of(record), 12)
            first = self.saved()
            # Counters move, and time goes by.
            self.github = GitHub(stars=7)
            tick_module.tick_issue(self.tick_of(record, now=NOW + timedelta(hours=1)), 12)
        self.assertEqual(self.saved(), first)
        self.assertEqual(first["issue"]["number"], 12)
        self.assertIn("/repos/riseproject-upstreaming/proj/branches/riscv64-dev", first["reads"])

    def test_the_project_item_is_read_once_saved_and_given_to_the_projection(self):
        for item, saved in ((self.item, self.item),
                            (issue_status.StatusError("HTTP 502", 502), {"error": 502})):
            with self.subTest(saved=saved):
                self.item = item
                self.board_reads.reset_mock()
                t = self.tick_of(self.record(activity="waiting_ci"), durable=True)
                with mock.patch("pipeline.tick.projections.project", return_value={}) as project, \
                        mock.patch.object(effects, "run", return_value={}), \
                        contextlib.redirect_stderr(io.StringIO()):
                    report = tick_module.tick_issue(t, 12)
                self.board_reads.assert_called_once()
                self.assertIs(project.call_args.args[-1], item)
                self.assertEqual(self.saved()["board_item"], saved)
                self.assertNotIn("skipped_issues", report)

    def test_github_down_skips_the_issue(self):
        self.github.fail = {"/issues/12"}
        with contextlib.redirect_stderr(io.StringIO()):
            report = tick_module.tick_issue(self.tick_of(self.record()), 12)
        self.assertEqual([s["issue"] for s in report["skipped_issues"]], [12])
        self.assertEqual(report["written"], [])
        self.assertFalse((self.root / ".state/github").exists())

    def test_a_dry_run_saves_nothing(self):
        with mock.patch.object(effects, "run", return_value={}), \
                contextlib.redirect_stderr(io.StringIO()):
            report = tick_module.tick_issue(self.tick_of(self.record(), dry_run=True), 12)
        self.assertIn(".state/github/issue-12.json", report["would_write"])
        self.assertFalse((self.root / ".state/github").exists())


class TestStatus(unittest.TestCase):
    def status(self, respond):
        return github_status.Status(collect.Api("t", session=Session(respond)))

    def test_an_answer_is_kept_and_cannot_be_changed_by_a_reader(self):
        github = GitHub()
        status = self.status(github.respond)
        status.get("/repos/o/r")["id"] = 99
        self.assertEqual(status.get("/repos/o/r")["id"], 2)
        self.assertEqual(len(github.urls), 1)
        status.forget()
        status.get("/repos/o/r")
        self.assertEqual(len(github.urls), 2)

    def test_a_failed_read_fails_again_without_a_request(self):
        urls = []

        def respond(url, **_kwargs):
            urls.append(url)
            return Response(body=b"{}", status=404)
        status = self.status(respond)
        for _ in range(2):
            with self.assertRaises(collect.CollectError):
                status.get("/repos/o/r")
        self.assertEqual(len(urls), 1)
        self.assertEqual(status.record(12, None, set())["reads"], {"/repos/o/r": {"error": 404}})

    def test_what_is_saved_holds_no_credential_no_counter_and_no_pull_request_of_others(self):
        secret = "ghp_" + "a" * 36
        slim = github_status.slim({
            "body": f"x {secret}", "url": "u", "html_url": "h", "comments_url": "c",
            "stargazers_count": 3, "user": {"id": 1, "login": "l", "type": "User", "x": 1}})
        self.assertEqual(slim, {"body": "x [redacted]", "html_url": "h",
                                "user": {"id": 1, "login": "l", "type": "User"}})

        def pull(number, name):
            return {"number": number, "head": {"repo": {"full_name": name, "owner": {}}}}
        pulls = [pull(1, "riseproject-upstreaming/proj"), pull(2, "someone/proj")]
        status = self.status(lambda _url, **_k: Response(body=json.dumps(pulls).encode()))
        status.paginate_all("/repos/o/r/pulls?state=open&per_page=100")
        [read] = status.record(12, None, set())["reads"].values()
        self.assertEqual([pr["number"] for pr in read["body"]], [1])


class TestTheRunsOfAnIssue(unittest.TestCase):
    def snap(self, *evidence, active=None):
        record = contribution(activity="agent_running", active_task=active)
        return tick_module.Snapshot({"c": record}, {}, {str(i): e for i, e in enumerate(evidence)})

    @staticmethod
    def task(key, at=NOW, **fields):
        return {"kind": "task", "data": {"dedupe_key": key}, "collected_at": at.isoformat(),
                **fields}

    def runs(self, snap, settled=()):
        with mock.patch("pipeline.collect.task_run",
                        side_effect=lambda _api, run: {"id": str(run), "name": None}), \
                mock.patch("pipeline.collect.task_runs",
                           return_value=[{"id": "8", "name": "k"}, {"id": "9", "name": "x"}]
                           ) as listing:
            found = [r["id"] for r in tick_module.issue_runs(None, snap, set(settled), NOW)]
        return found, listing.called

    def test_each_run_is_read_by_the_id_in_its_task_file(self):
        old = NOW - timedelta(days=40)
        snap = self.snap(self.task("k", old, run_id=1), self.task("late", run_id=2),
                         self.task("settled", run_id=3), self.task("old", old, run_id=4),
                         active={"dedupe_key": "k"})
        # The run of the requested task, however old, and a late Result.
        self.assertEqual(self.runs(snap, {"1", "3"}), (["1", "2"], False))

    def test_the_run_of_a_requested_task_without_an_id_is_looked_for_by_name(self):
        for task in (self.task("k"), self.task("k", run_id=None)):
            self.assertEqual(self.runs(self.snap(task, active={"dedupe_key": "k"})), (["8"], True))
        self.assertEqual(self.runs(self.snap(self.task("other"), active=None)), ([], False))


class TestThePool(IssueCase):
    """``tick._run`` around ``tick_issue``."""

    def run_tick(self, one, *, labeled=(), records=()):
        t = self.tick_of(*records, labeled={n: {"number": n} for n in labeled},
                         options=TickOptions(report=str(self.root / "report.json")))
        with mock.patch("pipeline.tick.load", return_value=t), \
                mock.patch("pipeline.tick.load_policy", return_value=POLICY), \
                mock.patch.dict("os.environ", {"GH_TOKEN": "t"}), \
                mock.patch("pipeline.tick.tick_issue", side_effect=one), \
                mock.patch("pipeline.tick.commit.identity", return_value={}), \
                mock.patch("pipeline.tick.commit.commit", return_value=None) as commit, \
                contextlib.redirect_stderr(io.StringIO()):
            code = tick_module.run(t.options)
        return code, json.loads((self.root / "report.json").read_text()), commit

    def test_the_labeled_and_the_tracked_issues_are_ticked_once_each(self):
        seen = []
        code, _report, commit = self.run_tick(
            lambda _t, number: seen.append(number) or {}, labeled=(40, 12),
            records=[self.record()])
        self.assertEqual((code, sorted(seen)), (0, [12, 40]))
        commit.assert_called_once()

    def test_an_issue_that_fails_fails_the_run_and_stops_no_other(self):
        def one(_t, number):
            if number == 12:
                raise RuntimeError("boom")
            return {"written": [str(number)]}
        code, report, commit = self.run_tick(one, labeled=(12, 13, 14))
        self.assertEqual((code, report["failed_issues"], report["written"]),
                         (1, [12], ["13", "14"]))
        # What the others changed is committed.
        commit.assert_called_once()

    def test_every_step_of_an_issue_runs_in_the_thread_that_ticks_it(self):
        threads = []

        def seen(result):
            def call(*_args, **_kwargs):
                threads.append(threading.get_ident())
                return result
            return call
        t = self.tick_of(self.record(activity="waiting_ci"), durable=True)
        with mock.patch("pipeline.observe_ci.read_ahead", side_effect=seen(None)), \
                mock.patch("pipeline.tick.projections.project", side_effect=seen({})), \
                mock.patch.object(effects, "run", side_effect=seen({})), \
                mock.patch.object(launch, "launch_all", side_effect=seen(([], []))), \
                contextlib.redirect_stderr(io.StringIO()):
            tick_module.tick_issue(t, 12)
        self.assertEqual(threads, [threading.get_ident()] * 4)


if __name__ == "__main__":
    unittest.main()
