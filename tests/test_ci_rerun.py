# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The trusted CI rerun (``ci_rerun``): what is rerun, the request and its
readback, the rerun recorded on the contribution, the rerun the controller
requests itself, the checks before any token, and the outcome the publication
job delivers."""

from __future__ import annotations

import copy
import json
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

import ci_evidence
import collect
import engine
import lifecycle
import schemas
from scripts import ci_rerun
from tests.helpers import NOW, SHA_A, SHA_B, SHA_C, contribution, policy

FIXTURES = Path(__file__).parent / "fixtures"
FORK = "riseproject-upstreaming/proj"
POLICY = policy()
WORK = {"dedupe_key": "example--proj/12@g0.r0:development_repair", "task": "development_repair",
        "revision": 0, "attempt": 1, "requested_at": NOW,
        "deadline_at": "2026-11-24T09:00:00+00:00", "launched_at": None, "reason_ids": [],
        "generation": 0, "feedback_evidence_ids": []}


def run(run_id, attempt=1, status="completed", head=SHA_A, conclusion="failure"):
    return {"id": run_id, "head_sha": head, "run_attempt": attempt, "status": status,
            "conclusion": conclusion, "workflow_id": 1, "event": "pull_request",
            "path": ".github/workflows/ci.yml"}


def job(job_id, run_id, conclusion="failure", name="Build riscv64", **extra):
    return {"id": job_id, "run_id": run_id, "name": name, "status": "completed",
            "conclusion": conclusion, "started_at": "x", "labels": [], **extra}


def snap(runs, jobs):
    return collect.CiSnapshot(repository={"id": 2, "full_name": FORK}, head_sha=SHA_A,
                              runs=runs, jobs_by_run=jobs)


class FakeApi:
    """The fork as the rerun reads and writes it."""

    def __init__(self, runs, *, refuse=None, land=True, head=SHA_A, upstream_head=None,
                 repository_id=2, parent_id=1, unreadable=()):
        self.runs = {r["id"]: dict(r) for r in runs}
        self.refuse, self.land, self.head = refuse, land, head
        # The branches of the fork: `riscv64-dev`, and `riscv64` when given.
        self.branches = {"riscv64-dev": head, "riscv64": upstream_head}
        self.repository_id, self.parent_id = repository_id, parent_id
        # Path suffixes whose read fails with a server error.
        self.unreadable = tuple(unreadable)
        self.posts: list[str] = []
        self.gets: list[str] = []

    def get(self, path):
        self.gets.append(path)
        if any(path.endswith(suffix) for suffix in self.unreadable):
            raise collect.CollectError(f"GET {path}: HTTP 502")
        if path.startswith(f"/repos/{FORK}/actions/runs/"):
            return copy.deepcopy(self.runs[int(path.rsplit("/", 1)[1])])
        if path.startswith(f"/repos/{FORK}/branches/"):
            name = path.rsplit("/", 1)[1]
            if self.branches.get(name):
                return {"name": name, "commit": {"sha": self.branches[name],
                                                 "commit": {"tree": {"sha": "t" * 40}},
                                                 "parents": []}}
        if path == f"/repos/{FORK}":
            return {"id": self.repository_id, "full_name": FORK, "default_branch": "main",
                    "fork": True, "parent": {"full_name": "example/proj", "id": self.parent_id}}
        raise collect.CollectError(f"GET {path}: HTTP 404")

    def paginate_all(self, path, **kwargs):
        if kwargs.get("report") is not None:
            kwargs["report"]["pages"] = 1
        return self.paginate(path)

    def paginate(self, path, *, key=None, max_pages=10):
        if path.startswith(f"/repos/{FORK}/actions/runs?head_sha="):
            return [copy.deepcopy(r) for r in self.runs.values()]
        if "/jobs" in path:
            run_id = int(path.split("/actions/runs/")[1].split("/")[0])
            return [job(run_id * 10, run_id)]
        raise collect.CollectError(f"GET {path}: HTTP 404")

    def mutate(self, method, path):
        self.posts.append(path)
        if self.refuse:
            raise urllib.error.HTTPError(path, self.refuse, "refused", {}, None)
        if self.land:
            run_id = int(path.split("/actions/runs/")[1].split("/")[0])
            self.runs[run_id]["run_attempt"] += 1
            self.runs[run_id]["status"] = "queued"


class TestTargets(unittest.TestCase):
    def test_flaky_and_interrupted_targets(self):
        s = snap([run(5), run(3, attempt=2), run(4, conclusion="success"), run(9, head=SHA_B)],
                 {5: [job(50, 5)], 3: [job(30, 3, "timed_out")],
                  4: [job(40, 4, "success")], 9: [job(90, 9)]})
        runs, in_progress = ci_rerun.targets(s, SHA_A, interrupted_only=False)
        self.assertEqual(runs, [{"run_id": 3, "from_attempt": 2}, {"run_id": 5, "from_attempt": 1}])
        self.assertFalse(in_progress)
        # Only a cancelled job, or one that lost its runner, is interrupted.
        s.jobs_by_run[5] = [job(50, 5, "cancelled")]
        s.jobs_by_run[3] = [job(30, 3, runner_lost=True)]
        runs, _ = ci_rerun.targets(s, SHA_A, interrupted_only=True)
        self.assertEqual([r["run_id"] for r in runs], [3, 5])
        s.jobs_by_run[3] = [job(30, 3, "timed_out")]
        runs, _ = ci_rerun.targets(s, SHA_A, interrupted_only=True)
        self.assertEqual([r["run_id"] for r in runs], [5])

    def test_in_progress_publishing_jobs_and_the_cap(self):
        s = snap([run(1, status="in_progress", conclusion=None), run(2)],
                 {1: [], 2: [job(20, 2, name="upload_pypi")]})
        runs, in_progress = ci_rerun.targets(s, SHA_A, interrupted_only=False)
        self.assertEqual((runs, in_progress), ([], True))
        many = snap([run(i) for i in range(1, 9)], {i: [job(i * 10, i)] for i in range(1, 9)})
        runs, _ = ci_rerun.targets(many, SHA_A, interrupted_only=False)
        self.assertEqual([r["run_id"] for r in runs], [1, 2, 3, 4, 5])
        # The latest attempt of a run is what is rerun.
        s = snap([run(7, attempt=1), run(7, attempt=3)], {7: [job(70, 7)]})
        runs, _ = ci_rerun.targets(s, SHA_A, interrupted_only=False)
        self.assertEqual(runs, [{"run_id": 7, "from_attempt": 3}])


class TestRequest(unittest.TestCase):
    def request(self, api, runs):
        return ci_rerun.request(api, FORK, SHA_A, runs, sleep=lambda _s: None)

    def test_a_rerun_is_requested_and_read_back(self):
        api = FakeApi([run(5), run(6)])
        receipt = self.request(api, [{"run_id": 5, "from_attempt": 1},
                                     {"run_id": 6, "from_attempt": 1}])
        self.assertEqual(receipt, {"status": "rerun", "runs": [
            {"run_id": 5, "from_attempt": 1, "run_attempt": 2},
            {"run_id": 6, "from_attempt": 1, "run_attempt": 2}]})
        self.assertEqual(api.posts, [f"/repos/{FORK}/actions/runs/5/rerun-failed-jobs",
                                     f"/repos/{FORK}/actions/runs/6/rerun-failed-jobs"])

    def test_a_landed_rerun_is_never_requested_again(self):
        api = FakeApi([run(5, attempt=2)])
        receipt = self.request(api, [{"run_id": 5, "from_attempt": 1}])
        self.assertEqual((receipt["status"], api.posts), ("rerun", []))

    def test_stale_refused_and_unconfirmed(self):
        self.assertEqual(self.request(FakeApi([run(5, head=SHA_B)]),
                                      [{"run_id": 5, "from_attempt": 1}])["status"], "stale")
        for code in (403, 404, 422):
            api = FakeApi([run(5)], refuse=code)
            self.assertEqual(self.request(api, [{"run_id": 5, "from_attempt": 1}])["status"],
                             "refused")
        api = FakeApi([run(5)], refuse=502)
        self.assertEqual(self.request(api, [{"run_id": 5, "from_attempt": 1}])["status"],
                         "unconfirmed")
        api = FakeApi([run(5)], land=False)
        self.assertEqual(self.request(api, [{"run_id": 5, "from_attempt": 1}])["status"],
                         "unconfirmed")

    def test_the_api_admits_only_the_one_write(self):
        api = ci_rerun.Api(token="t", opener=lambda *_a, **_k: self.fail("no request"))
        for method, path in (("POST", f"/repos/{FORK}/actions/runs/5/rerun"),
                             ("POST", f"/repos/{FORK}/actions/runs/5/cancel"),
                             ("DELETE", f"/repos/{FORK}/actions/runs/5/rerun-failed-jobs"),
                             ("POST", f"/repos/{FORK}/actions/runs/../5/rerun-failed-jobs"),
                             ("POST", f"/repos/{FORK}/actions/jobs/5/rerun"),
                             ("POST", f"/repos/{FORK}/pulls")):
            with self.subTest(path=path), self.assertRaises(ci_rerun.RerunError):
                api.mutate(method, path)
        calls = []

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

            def read(self, _n):
                return b""

        reader = FakeApi([run(5)])
        api = ci_rerun.Api(token="t", reader=reader,
                           opener=lambda req, timeout: calls.append(req) or Response())
        api.mutate("POST", f"/repos/{FORK}/actions/runs/5/rerun-failed-jobs")
        # Reads go through the reader, never with the fork token.
        self.assertEqual(api.get(f"/repos/{FORK}/actions/runs/5")["id"], 5)
        self.assertEqual(len(api.paginate(f"/repos/{FORK}/actions/runs?head_sha={SHA_A}")), 1)
        self.assertEqual([(r.get_method(), r.full_url) for r in calls],
                         [("POST", f"https://api.github.com/repos/{FORK}/actions/runs/5"
                                   "/rerun-failed-jobs")])


RUNS = [{"run_id": 5, "from_attempt": 1}, {"run_id": 6, "from_attempt": 2}]


class TestRecorded(unittest.TestCase):
    """``ci_rerun`` of a record: the runs asked for, the attempts read back,
    and what the CI observation waits for."""

    def test_the_rerun_names_its_runs_and_the_attempt_each_was_at(self):
        asked = ci_rerun.recorded(SHA_A, RUNS, "ci-2-6-2")
        self.assertEqual(asked, {"head_sha": SHA_A, "evidence_id": "ci-2-6-2", "runs": [
            {"run_id": 5, "from_attempt": 1, "run_attempt": None},
            {"run_id": 6, "from_attempt": 2, "run_attempt": None}]})
        schemas.validate("contribution", contribution(ci_rerun=asked))
        done = ci_rerun.recorded(SHA_A, [dict(RUNS[0], run_attempt=2),
                                         dict(RUNS[1], run_attempt=3)])
        self.assertEqual([r["run_attempt"] for r in done["runs"]], [2, 3])
        self.assertIsNone(done["evidence_id"])
        schemas.validate("contribution", contribution(ci_rerun=done))
        # A rerun names at least one run, and at most ``MAX_RUNS``.
        with self.assertRaises(ci_rerun.RerunError):
            ci_rerun.recorded(SHA_A, [])
        many = [{"run_id": i, "from_attempt": 1} for i in range(1, 9)]
        self.assertEqual(len(ci_rerun.recorded(SHA_A, many)["runs"]), ci_rerun.MAX_RUNS)

    def test_a_rerun_is_pending_until_every_attempt_is_recorded(self):
        self.assertIsNone(ci_rerun.pending(contribution()))
        self.assertIsNone(ci_rerun.pending(contribution(ci_rerun=None)))
        asked = ci_rerun.recorded(SHA_A, RUNS)
        self.assertEqual(ci_rerun.pending(contribution(ci_rerun=asked)), asked)
        half = ci_rerun.recorded(SHA_A, [dict(RUNS[0], run_attempt=2), RUNS[1]])
        self.assertEqual(ci_rerun.pending(contribution(ci_rerun=half)), half)
        done = ci_rerun.recorded(SHA_A, [dict(RUNS[0], run_attempt=2),
                                         dict(RUNS[1], run_attempt=3)])
        self.assertIsNone(ci_rerun.pending(contribution(ci_rerun=done)))

    def test_a_snapshot_behind_a_recorded_rerun_is_awaited(self):
        done = contribution(ci_rerun=ci_rerun.recorded(
            SHA_A, [dict(RUNS[0], run_attempt=2), dict(RUNS[1], run_attempt=3)]))
        self.assertTrue(ci_rerun.awaited(done, SHA_A, {5: 1, 6: 3}))
        self.assertFalse(ci_rerun.awaited(done, SHA_A, {5: 2, 6: 3}))
        # A run the snapshot does not show is not awaited, nor is a rerun of
        # another head, nor a record without one.
        self.assertFalse(ci_rerun.awaited(done, SHA_A, {7: 1}))
        self.assertFalse(ci_rerun.awaited(done, SHA_B, {5: 1}))
        self.assertFalse(ci_rerun.awaited(contribution(), SHA_A, {5: 1}))
        self.assertFalse(ci_rerun.awaited(contribution(ci_rerun=None), SHA_A, {5: 1}))
        # A rerun still to be requested is awaited whatever the snapshot shows.
        asked = contribution(ci_rerun=ci_rerun.recorded(SHA_A, RUNS))
        self.assertTrue(ci_rerun.awaited(asked, SHA_A, {5: 9, 6: 9}))
        self.assertTrue(ci_rerun.awaited(asked, SHA_A, {}))
        self.assertFalse(ci_rerun.awaited(asked, SHA_B, {}))


def asking(runs=({"run_id": 5, "from_attempt": 1},), head=SHA_A, **over):
    """A record in `development.waiting_ci` that asks for a rerun of ``runs``
    on ``head``."""
    return contribution(ci_rerun=ci_rerun.recorded(head, list(runs), "ci-2-5-1"), **over)


def handoff_asking(review=None, head=SHA_B):
    """A record in `handoff.preparing` at the step of the tests, whose clean
    head is ``SHA_B`` on `riscv64`, asking for a rerun on ``head``, and the
    evidence of its accepted submission rewrite."""
    record = contribution(phase="handoff", activity="preparing", clean_head_sha=SHA_B,
                          submission_rewrite_id="rewrite-1",
                          ci_rerun=ci_rerun.recorded(head, [{"run_id": 5, "from_attempt": 1}]))
    return record, {"rewrite-1": {"evidence_id": "rewrite-1", "data": review or {}}}


class Mint:
    """The fork token of one effect, and how often it was asked for."""

    def __init__(self):
        self.calls = 0

    def __call__(self):
        self.calls += 1
        return "fork-token"


class TestRerunInterrupted(unittest.TestCase):
    """The rerun the controller requests itself for a record that asks for
    one: the stale fence, the read before the request, and the one mint."""

    def rerun(self, record, api, evidence=None, mint=None):
        """The receipt, the mint, and the tokens the write API was built
        with (the write itself goes to ``api``)."""
        mint = mint or Mint()
        tokens = []

        def writer(token=None, reader=None, **_kwargs):
            tokens.append(token)
            self.assertIs(reader, api)
            return api

        with mock.patch.object(ci_rerun, "Api", writer):
            receipt = ci_rerun.rerun_interrupted(record, evidence or {}, read_api=api, mint=mint,
                                                 sleep=lambda _s: None)
        return receipt, mint, tokens

    def test_the_rerun_is_requested_with_one_minted_token_and_read_back(self):
        api = FakeApi([run(5), run(6, attempt=2)])
        receipt, mint, tokens = self.rerun(asking(RUNS), api)
        self.assertEqual(receipt, {"status": "rerun", "runs": [
            {"run_id": 5, "from_attempt": 1, "run_attempt": 2},
            {"run_id": 6, "from_attempt": 2, "run_attempt": 3}]})
        self.assertEqual(api.posts, [f"/repos/{FORK}/actions/runs/5/rerun-failed-jobs",
                                     f"/repos/{FORK}/actions/runs/6/rerun-failed-jobs"])
        # One token for the whole request, whatever the number of runs.
        self.assertEqual((mint.calls, tokens), (1, ["fork-token"]))

    def test_a_rerun_that_already_landed_needs_no_request_and_no_token(self):
        api = FakeApi([run(5, attempt=2), run(6, attempt=4)])
        receipt, mint, tokens = self.rerun(asking(RUNS), api)
        self.assertEqual(receipt, {"status": "rerun", "runs": [
            {"run_id": 5, "from_attempt": 1, "run_attempt": 2},
            {"run_id": 6, "from_attempt": 2, "run_attempt": 4}]})
        self.assertEqual((api.posts, mint.calls, tokens), ([], 0, []))

    def test_a_partly_landed_rerun_requests_only_the_runs_that_did_not_land(self):
        api = FakeApi([run(5, attempt=2), run(6, attempt=2)])
        receipt, mint, _tokens = self.rerun(asking(RUNS), api)
        self.assertEqual((receipt["status"], [r["run_attempt"] for r in receipt["runs"]]),
                         ("rerun", [2, 3]))
        self.assertEqual(api.posts, [f"/repos/{FORK}/actions/runs/6/rerun-failed-jobs"])
        self.assertEqual(mint.calls, 1)

    def test_the_stale_fence_holds_before_any_token(self):
        other_state = asking(activity="fix_needed")
        cases = {
            "the state reruns nothing": (other_state, FakeApi([run(5)])),
            "the recorded head moved": (asking(head=SHA_B), FakeApi([run(5, head=SHA_B)],
                                                                    head=SHA_B)),
            "the branch moved": (asking(), FakeApi([run(5)], head=SHA_B)),
            "the branch is gone": (asking(), FakeApi([run(5)], head=None)),
            "the run is on another head": (asking(), FakeApi([run(5, head=SHA_B)])),
        }
        for name, (record, api) in cases.items():
            with self.subTest(case=name):
                receipt, mint, tokens = self.rerun(record, api)
                self.assertEqual(receipt, {"status": "stale", "runs": []})
                self.assertEqual((api.posts, mint.calls, tokens), ([], 0, []))
        # The fence of a state that reruns nothing reads nothing either.
        api = FakeApi([run(5)])
        self.rerun(other_state, api)
        self.assertEqual(api.gets, [])

    def test_another_repository_at_the_fork_name_is_refused(self):
        for name, api in (("id", FakeApi([run(5)], repository_id=3)),
                          ("parent", FakeApi([run(5)], parent_id=7))):
            with self.subTest(changed=name):
                mint = Mint()
                with self.assertRaisesRegex(ci_rerun.RerunError, "fork identity changed"):
                    self.rerun(asking(), api, mint=mint)
                self.assertEqual((api.posts, mint.calls), ([], 0))

    def test_a_failed_read_is_unconfirmed_and_nothing_is_requested(self):
        for suffix in (f"/repos/{FORK}", "/branches/riscv64-dev", "/actions/runs/5"):
            with self.subTest(unreadable=suffix):
                api = FakeApi([run(5)], unreadable=(suffix,))
                receipt, mint, _tokens = self.rerun(asking(), api)
                self.assertEqual(receipt, {"status": "unconfirmed", "runs": []})
                self.assertEqual((api.posts, mint.calls), ([], 0))

    def test_a_refused_or_unread_request_is_no_rerun(self):
        receipt, mint, _tokens = self.rerun(asking(), FakeApi([run(5)], refuse=403))
        self.assertEqual((receipt["status"], mint.calls), ("refused", 1))
        receipt, mint, _tokens = self.rerun(asking(), FakeApi([run(5)], land=False))
        self.assertEqual((receipt["status"], mint.calls), ("unconfirmed", 1))

    def test_a_record_that_asks_for_no_rerun_is_refused(self):
        done = contribution(ci_rerun=ci_rerun.recorded(
            SHA_A, [{"run_id": 5, "from_attempt": 1, "run_attempt": 2}]))
        for record in (contribution(), done):
            api, mint = FakeApi([run(5)]), Mint()
            with self.assertRaisesRegex(ci_rerun.RerunError, "asks for no rerun"):
                self.rerun(record, api, mint=mint)
            self.assertEqual((api.gets, api.posts, mint.calls), ([], [], 0))

    def test_in_handoff_the_fence_is_the_clean_head_on_the_upstream_branch(self):
        # The clean head on `riscv64`, whatever `riscv64-dev` holds.
        record, evidence = handoff_asking()
        api = FakeApi([run(5, head=SHA_B)], head=SHA_C, upstream_head=SHA_B)
        receipt, mint, _tokens = self.rerun(record, api, evidence)
        self.assertEqual((receipt["status"], receipt["runs"][0]["run_attempt"], mint.calls),
                         ("rerun", 2, 1))
        self.assertNotIn(f"/repos/{FORK}/branches/riscv64-dev", api.gets)
        # `riscv64` moved off the clean head, or is gone.
        for upstream_head in (SHA_C, None):
            api = FakeApi([run(5, head=SHA_B)], upstream_head=upstream_head)
            receipt, mint, _tokens = self.rerun(record, api, evidence)
            self.assertEqual((receipt["status"], api.posts, mint.calls), ("stale", [], 0))
        # A rerun asked for on another head than the one CI of the clean
        # head is on.
        record, evidence = handoff_asking(head=SHA_A)
        api = FakeApi([run(5)], upstream_head=SHA_B)
        receipt, mint, _tokens = self.rerun(record, api, evidence)
        self.assertEqual((receipt["status"], api.gets, mint.calls), ("stale", [], 0))
        # No clean head is recorded.
        record, evidence = handoff_asking()
        record["clean_head_sha"] = None
        receipt, mint, _tokens = self.rerun(record, FakeApi([run(5, head=SHA_B)],
                                                            upstream_head=SHA_B), evidence)
        self.assertEqual((receipt["status"], mint.calls), ("stale", 0))

    def test_in_handoff_ci_of_the_approved_head_is_rerun_when_it_has_the_clean_tree(self):
        review = {"clean_tree": "t" * 40, "candidate_tree": "t" * 40, "approved_head": SHA_A}
        record, evidence = handoff_asking(review, head=SHA_A)
        self.assertEqual(ci_rerun.expected_head(record, evidence), SHA_A)
        self.assertEqual((ci_rerun.target_ref(record, SHA_A), ci_rerun.target_ref(record, SHA_B)),
                         ("riscv64-dev", "riscv64"))
        api = FakeApi([run(5)], head=SHA_C, upstream_head=SHA_B)
        receipt, mint, _tokens = self.rerun(record, api, evidence)
        self.assertEqual((receipt["status"], mint.calls), ("rerun", 1))
        # The clean head itself is not the head of that CI then.
        record, evidence = handoff_asking(review, head=SHA_B)
        receipt, _mint, _tokens = self.rerun(record, FakeApi([run(5, head=SHA_B)],
                                                             upstream_head=SHA_B), evidence)
        self.assertEqual(receipt["status"], "stale")


class TestRunnerLoss(unittest.TestCase):
    """The annotations GitHub writes on a job whose runner was lost, and
    others that are not a runner loss."""

    def test_the_fixture_annotations(self):
        fixture = json.loads((FIXTURES / "runner-lost-annotations.json").read_text())
        for message in fixture["runner_lost"]:
            self.assertTrue(ci_rerun.runner_lost(message), message)
        for message in fixture["not_runner_lost"]:
            self.assertFalse(ci_rerun.runner_lost(message), message)
        self.assertFalse(ci_rerun.runner_lost(None))

    def test_the_snapshot_classifies_failed_jobs_by_failure_annotations(self):
        fixture = json.loads((FIXTURES / "runner-lost-annotations.json").read_text())
        reads = []

        class Api:
            def paginate_all(self, path, **kwargs):
                if kwargs.get("report") is not None:
                    kwargs["report"]["pages"] = 1
                return self.paginate(path)

            def paginate(self, path, *, key=None, max_pages=10):
                reads.append(path)
                if path.startswith(f"/repos/{FORK}/check-runs/1/"):
                    return [{"annotation_level": "failure", "message": fixture["runner_lost"][0]}]
                if path.startswith(f"/repos/{FORK}/check-runs/2/"):
                    return [{"annotation_level": "warning", "message": fixture["runner_lost"][0]},
                            {"annotation_level": "failure", "message": "exit code 1"}]
                return []

        s = snap([run(5)], {5: [job(1, 5), job(2, 5), job(3, 5, "cancelled"),
                                job(4, 5, "success")]})
        collect.classify_interruptions(Api(), FORK, s)
        self.assertEqual([j["runner_lost"] for j in s.jobs_by_run[5]], [True, False, False, False])
        # The two failed jobs and the cancelled one are read; the cancelled
        # one names no known cause.
        self.assertEqual(len(reads), 3)
        self.assertEqual([j.get("cancel_cause") for j in s.jobs_by_run[5]],
                         [None, None, "unknown", None])
        self.assertFalse(ci_evidence.job_executed(s.jobs_by_run[5][0]))
        self.assertTrue(ci_evidence.job_interrupted(s.jobs_by_run[5][0]))


class TestCancelCause(unittest.TestCase):
    """The cause of a cancelled job is read from its annotations: the
    fail-fast strategy of its matrix and a concurrency group are no outcome,
    and every other cancel interrupts the job."""

    def test_the_messages_of_each_cause(self):
        fixture = json.loads((FIXTURES / "cancel-annotations.json").read_text())
        for cause in ci_evidence.CANCEL_CAUSE_NAMES:
            for message in fixture[cause]:
                with self.subTest(cause=cause, message=message):
                    self.assertEqual(ci_evidence.cancel_cause([message]), cause)
        self.assertEqual(ci_evidence.cancel_cause([]), "unknown")
        self.assertEqual(ci_evidence.cancel_cause([None, 3]), "unknown")
        # A known message wins over the generic ones beside it, in the order
        # of `CANCEL_CAUSES`.
        self.assertEqual(ci_evidence.cancel_cause(
            ["The operation was canceled.", fixture["no_runner"][0]]), "no_runner")
        self.assertEqual(ci_evidence.cancel_cause(
            [fixture["no_runner"][0], fixture["fail_fast"][0]]), "fail_fast")

    def test_an_ignored_cancel_is_no_outcome(self):
        for cause in ci_evidence.CANCEL_CAUSE_NAMES:
            with self.subTest(cause=cause):
                j = job(1, 5, "cancelled", cancel_cause=cause)
                self.assertFalse(ci_evidence.job_executed(j))
                self.assertEqual(ci_evidence.job_interrupted(j),
                                 cause not in ci_evidence.IGNORED_CANCELS)
                self.assertEqual(ci_evidence.job_cancelled(j),
                                 cause not in ci_evidence.IGNORED_CANCELS)
        # An unclassified cancelled job is interrupted, as it always was.
        self.assertTrue(ci_evidence.job_interrupted(job(1, 5, "cancelled")))

    def test_the_snapshot_classifies_cancelled_jobs_within_the_bound(self):
        fixture = json.loads((FIXTURES / "cancel-annotations.json").read_text())
        reads = []
        causes = {1: "fail_fast", 2: "no_runner", 3: "unsupported_runner", 4: "concurrency"}

        class Api:
            def paginate_all(self, path, **kwargs):
                if kwargs.get("report") is not None:
                    kwargs["report"]["pages"] = 1
                return self.paginate(path)

            def paginate(self, path, *, key=None, max_pages=10):
                reads.append(path)
                cause = causes.get(int(path.split("/check-runs/")[1].split("/")[0]))
                return [{"annotation_level": "failure", "message": fixture[cause][0]}] \
                    if cause else []

        bound = collect.MAX_CLASSIFIED_JOBS
        jobs = [job(i, 5, "cancelled") for i in range(1, bound + 3)]
        s = snap([run(5)], {5: jobs})
        collect.classify_interruptions(Api(), FORK, s)
        self.assertEqual(len(reads), bound)
        self.assertEqual([j["cancel_cause"] for j in jobs[:5]],
                         ["fail_fast", "no_runner", "unsupported_runner", "concurrency", "unknown"])
        # A cancelled job beyond the bound is not read; its cause is unknown.
        self.assertEqual([j["cancel_cause"] for j in jobs[bound:]], ["unknown", "unknown"])
        recorded = ci_evidence._evidence_job(jobs[0])
        self.assertEqual((recorded["cancel_cause"], recorded.get("interrupted")), ("fail_fast", None))
        recorded = ci_evidence._evidence_job(jobs[1])
        self.assertEqual((recorded["cancel_cause"], recorded["interrupted"]), ("no_runner", True))

    def test_ignored_cancels_do_not_interrupt_ci(self):
        def verdict(cause, *, failed=False):
            jobs = [job(1, 5, "failure" if failed else "success", name="build"),
                    job(2, 5, "cancelled", name="build other", cancel_cause=cause,
                        runner_lost=False)]
            return ci_evidence.evaluate(
                runs=[run(5)], jobs_by_run={5: jobs}, head_sha=SHA_A, required_job_patterns=[],
                expected_wheels=[], produced_wheels=[])

        for cause in sorted(ci_evidence.IGNORED_CANCELS):
            with self.subTest(cause=cause):
                self.assertEqual(verdict(cause).state, "passed")
                v = verdict(cause, failed=True)
                self.assertEqual((v.state, v.interrupted_jobs), ("failed", []))
        for cause in ("no_runner", "unsupported_runner", "unknown"):
            with self.subTest(cause=cause):
                v = verdict(cause)
                self.assertEqual((v.state, [j["id"] for j in v.interrupted_jobs]),
                                 ("not_executed", [2]))


def no_change_proposal(record, **over):
    p = {"schema_version": 1, "contribution_id": record["contribution_id"], "outcome": "no_change",
         "expected_revision": 0, "expected_head": SHA_A, "operation": "none",
         "diagnosis": "the runner image lost its network", "progress": "none",
         "changed_files": [], "patch_digest": None, "ref": "riscv64-dev",
         "reconstruction_base": None, "fork_repository_id": 2, "reason_ids": ["ci-0"]}
    p.update(over)
    return p


def task(**over):
    t = {"contribution_id": "example--proj/12", "revision": 0, "expected_head": SHA_A,
         "fork": FORK, "fork_repository_id": 2, "allowed_operations": ["append"],
         "allowed_paths": ["a"], "reason_ids": ["ci-0"], "ref": "riscv64-dev",
         "task": "development_repair", "generation": 0, "dedupe_key": WORK["dedupe_key"]}
    t.update(over)
    return t


def repair_record(**over):
    return contribution(activity="agent_running", active_task=dict(WORK),
                        last_ci_evidence_id="ci-2-5-1", plan_evidence_id="plan-1",
                        scope_paths=["a"], scope_coverage_complete=True, **over)


class TestPreflight(unittest.TestCase):
    def preflight(self, record=None, t=None, proposal=None, pol=POLICY, lookup=None):
        record = record or repair_record()
        return ci_rerun.preflight(
            record=record, task=t or task(), proposal=proposal or no_change_proposal(record),
            policy=pol, now=NOW,
            fork_lookup=lookup or (lambda name: {"id": 2, "full_name": FORK, "archived": False}))

    def test_a_rerun_needs_every_check(self):
        schemas.validate("proposal", no_change_proposal(repair_record()))
        self.assertEqual(self.preflight(), {"rerun": True, "fork_name": "proj", "reason": None})
        # A `development_patch` task carries no feedback: its `no_change` Result
        # is published by the rerun as well, as the reconciler requires.
        patch = repair_record()
        patch["active_task"]["task"] = "development_patch"
        self.assertEqual(self.preflight(record=patch, t=task(task="development_patch")),
                         {"rerun": True, "fork_name": "proj", "reason": None})
        carried = repair_record()
        carried["active_task"]["feedback_evidence_ids"] = ["review-1"]
        exhausted = repair_record(budget=dict(repair_record()["budget"], reruns={
            "head_sha": SHA_A, "count": lifecycle.budget_limit("test_reruns", POLICY)}))
        paused = repair_record(paused=True, paused_reason="hold", paused_by="human",
                               paused_at=NOW)
        cases = {
            "feedback": dict(record=carried),
            "exhausted": dict(record=exhausted),
            "paused": dict(record=paused),
            "upstream revision": dict(t=task(task="upstream_revision")),
            "read-only": dict(pol=policy(read_only=True)),
            "patch": dict(proposal=no_change_proposal(repair_record(), outcome="patch")),
            "other fork": dict(lookup=lambda name: {"id": 3, "full_name": FORK}),
            "unreadable fork": dict(lookup=lambda name: (_ for _ in ()).throw(OSError("x"))),
        }
        for name, kwargs in cases.items():
            with self.subTest(case=name):
                out = self.preflight(**kwargs)
                self.assertFalse(out["rerun"])
                self.assertEqual(out["fork_name"], "")


class TestPublish(unittest.TestCase):
    def publish(self, api, record=None, t=None):
        with mock.patch.dict("os.environ", {"UPSTREAMING_PUBLISH_ATTEMPT": "1"}):
            return ci_rerun.publish(record=record or repair_record(), task=t or task(), api=api,
                                    policy=POLICY, now=NOW, sleep=lambda _s: None)

    def test_a_rerun_delivers_the_attempts_it_read_back(self):
        out = self.publish(FakeApi([run(5)]))
        self.assertEqual((out["status"], out["stage"]), ("no_change", "ci_rerun"))
        self.assertEqual(out["rerun"], {"status": "rerun", "head_sha": SHA_A, "runs": [
            {"run_id": 5, "from_attempt": 1, "run_attempt": 2}]})
        self.assertNotIn("operation", out)
        self.assertIsNone(ci_rerun.receipt_problem(out, repair_record()))
        # What the reconciler records of it on the contribution.
        done = ci_rerun.recorded(out["rerun"]["head_sha"], out["rerun"]["runs"], "ci-2-5-1")
        self.assertIsNone(ci_rerun.pending(repair_record(ci_rerun=done)))

    def test_a_task_without_the_task_identity_is_stale_and_never_written(self):
        for drop in (("generation", "dedupe_key"), ("generation",), ("dedupe_key",)):
            with self.subTest(drop=drop):
                api = FakeApi([run(5)])
                t = {k: v for k, v in task().items() if k not in drop}
                out = self.publish(api, t=t)
                self.assertEqual((out["status"], out["reason"], out["failure_class"]),
                                 ("rejected", "publication check: the task names no task identity",
                                  "stale"))
                self.assertEqual(api.posts, [])

    def test_the_other_outcomes(self):
        out = self.publish(FakeApi([run(5, attempt=2, status="in_progress", conclusion=None)]))
        self.assertEqual((out["status"], out["rerun"]["status"]), ("no_change", "superseded"))
        # Another run in progress on its first attempt does not hold the
        # completed failed run back: that run is rerun.
        out = self.publish(FakeApi([run(4, status="in_progress", conclusion=None), run(5)]))
        self.assertEqual((out["rerun"]["status"], [r["run_id"] for r in out["rerun"]["runs"]]),
                         ("rerun", [5]))
        out = self.publish(FakeApi([run(5, attempt=2)]))
        self.assertEqual((out["status"], out["rerun"]["status"]), ("no_change", "superseded"))
        # An earlier attempt reran only run 4: the retry reruns run 5 instead
        # of reading the rerun in progress as superseding it.
        out = self.publish(FakeApi([run(4, attempt=2, status="in_progress", conclusion=None),
                                    run(5)]))
        self.assertEqual((out["rerun"]["status"], [r["run_id"] for r in out["rerun"]["runs"]]),
                         ("rerun", [5]))
        # The answered run already has a newer attempt: only the other runs.
        out = self.publish(FakeApi([run(4), run(5, attempt=2)]))
        self.assertEqual((out["rerun"]["status"], [r["run_id"] for r in out["rerun"]["runs"]]),
                         ("rerun", [4]))
        api = FakeApi([run(5)])
        api.paginate = lambda path, **_k: ([copy.deepcopy(r) for r in api.runs.values()]
                                           if "head_sha=" in path else [job(50, 5, "success")])
        out = self.publish(api)
        self.assertEqual((out["status"], out["rerun"]["status"]), ("no_change", "nothing_to_rerun"))
        self.assertIsNone(ci_rerun.receipt_problem(out, repair_record()))
        out = self.publish(FakeApi([run(5)], head=SHA_B))
        self.assertEqual((out["status"], out["failure_class"]), ("rejected", "stale"))
        out = self.publish(FakeApi([run(5)]), record=repair_record(paused=True,
                                                                     paused_reason="hold",
                                                                     paused_by="human",
                                                                     paused_at=NOW))
        self.assertEqual((out["status"], out["failure_class"]), ("rejected", "stale"))
        out = self.publish(FakeApi([run(5)], refuse=422))
        self.assertEqual((out["status"], out["failure_class"], out["rerun"]["status"]),
                         ("infra_error", "infrastructure", "refused"))
        self.assertTrue(ci_rerun.receipt_problem(out, repair_record()))
        out = self.publish(FakeApi([run(5)], land=False))
        self.assertEqual((out["status"], out["failure_class"], out["rerun"]["status"]),
                         ("infra_error", "infrastructure", "unconfirmed"))
        self.assertTrue(ci_rerun.receipt_problem(out, repair_record()))


class TestReceiptShape(unittest.TestCase):
    """A malformed receipt is a problem for every answered status, never an
    error in the reconciler."""

    def test_malformed_runs(self):
        record = repair_record()
        good = {"run_id": 5, "from_attempt": 1, "run_attempt": 2}
        bad_runs = [["x"], [{"run_id": 5}], [dict(good, from_attempt="1")],
                    [dict(good, run_attempt=1)], [dict(good, run_id=True)], [good] * 6]
        for status in ci_rerun.ANSWERED:
            for runs in bad_runs:
                with self.subTest(status=status, runs=runs):
                    out = {"stage": "ci_rerun", "rerun": {"status": status, "runs": runs}}
                    self.assertTrue(ci_rerun.receipt_problem(out, record))
        out = {"stage": "ci_rerun", "rerun": {"status": "nothing_to_rerun", "runs": [good]}}
        self.assertTrue(ci_rerun.receipt_problem(out, record))

    def test_a_rerun_receipt_must_match_the_record(self):
        api = FakeApi([run(5)])
        with mock.patch.dict("os.environ", {"UPSTREAMING_PUBLISH_ATTEMPT": "1"}):
            out = ci_rerun.publish(record=repair_record(), task=task(), api=api, policy=POLICY,
                                   now=NOW, sleep=lambda _s: None)
        record = repair_record()
        self.assertIsNone(ci_rerun.receipt_problem(out, record))
        # The receipt of a rerun names the recorded head and at least one run.
        moved = dict(record, fork=dict(record["fork"], head_sha=SHA_B))
        self.assertEqual(ci_rerun.receipt_problem(out, moved),
                         "the CI rerun receipt does not match the record")
        for rerun in (dict(out["rerun"], head_sha=SHA_B), dict(out["rerun"], runs=[]),
                      {k: v for k, v in out["rerun"].items() if k != "head_sha"}):
            with self.subTest(rerun=rerun):
                self.assertEqual(ci_rerun.receipt_problem(dict(out, rerun=rerun), record),
                                 "the CI rerun receipt does not match the record")
        # Another stage, no receipt, or a status that is no answer.
        self.assertTrue(ci_rerun.receipt_problem(dict(out, stage="push"), record))
        self.assertTrue(ci_rerun.receipt_problem({"stage": "ci_rerun"}, record))
        for status in sorted(set(ci_rerun.STATUSES) - set(ci_rerun.ANSWERED)):
            with self.subTest(status=status):
                self.assertTrue(ci_rerun.receipt_problem(
                    dict(out, rerun=dict(out["rerun"], status=status)), record))


class TestStates(unittest.TestCase):
    def test_the_states_that_rerun_interrupted_ci_are_the_table_rows(self):
        rows = {state for state in lifecycle.LIFECYCLE
                if any(e.verb == "rerun_interrupted_ci" for e in lifecycle.state_edges(state))}
        self.assertEqual(rows, {"development.waiting_ci", "handoff.preparing"})
        # In `handoff.preparing` the row is one of the step of the tests.
        edge = lifecycle.find_edge("handoff.preparing", "rerun_interrupted_ci")
        self.assertEqual(lifecycle.step_guard(edge.transition), lifecycle.CLEAN_HEAD_TESTS_DUE)
        record, _evidence = handoff_asking()
        steps = {
            lifecycle.STEP_REWRITE: dict(record, submission_rewrite_id=None, clean_head_sha=None),
            lifecycle.STEP_UPSTREAM_BRANCH: dict(record, clean_head_sha=None),
            lifecycle.STEP_TESTS: record,
            lifecycle.STEP_PACKAGE: dict(record, clean_head_ci_evidence_id="ci-2-8-1"),
        }
        for step, rec in steps.items():
            with self.subTest(step=step):
                self.assertEqual(lifecycle.submission_step(rec), step)
                self.assertEqual(ci_rerun.watches_interrupted(rec), step == lifecycle.STEP_TESTS)
        self.assertTrue(ci_rerun.watches_interrupted(contribution(activity="waiting_ci")))
        for activity in ("fix_needed", "agent_running"):
            self.assertFalse(ci_rerun.watches_interrupted(contribution(activity=activity)))
        self.assertFalse(ci_rerun.watches_interrupted(
            dict(record, activity="waiting_upstream_pr")))

    def test_the_row_needs_the_rerun_it_records(self):
        """`rerun_interrupted_ci` records the runs and the attempt each is at
        in ``ci_rerun``; the controller requests the rerun in its next pass."""
        for state in ("development.waiting_ci", "handoff.preparing"):
            edge = lifecycle.find_edge(state, "rerun_interrupted_ci")
            with self.subTest(state=state):
                self.assertIn("ci_rerun", {s.split("=", 1)[0]
                                           for s in edge.transition.effects.sets})


class TestEngineWiring(unittest.TestCase):
    def test_every_rerun_verb_is_taken(self):
        self.assertEqual(engine.OPEN_DECISIONS, {})
        self.assertEqual(engine.UNWIRED_VERBS, frozenset())
        for verb, module in (("request_ci_rerun", "controller.reconcile"),
                             ("rerun_interrupted_ci", "controller.observe_ci"),
                             ("exhaust_test_reruns", "controller.observe_ci")):
            self.assertEqual(engine.PIPELINE_VERBS[verb], module)
        self.assertNotIn("answered_ci_run", engine.BESIDE_ROW)
        self.assertEqual(engine.BESIDE_ROW["ci_rerun_recorded"], ("ci_rerun",))


if __name__ == "__main__":
    unittest.main()
