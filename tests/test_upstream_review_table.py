# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Upstream review and release on the table's rows.

``upstream_review.waiting_ci_or_review`` is observed by its rows (merge, closure,
head change, explanation, actionable review, CI failure once per head and
run); the Result of a revision task is folded by the rows of
``upstream_review.agent_running``; a revision task is allocated by the rows of
``upstream_review.fix_needed``; nothing parks from upstream review without a
command; ``release_wait.idle`` is observed by its rows.
"""

from __future__ import annotations

import contextlib
import copy
import io
import unittest
from datetime import datetime
from unittest import mock

from pipeline import (
    ci_evidence,
    collect,
    commands,
    engine,
    lifecycle,
    release,
    schemas,
    status_ledger,
)
from pipeline import (
    tick as tick_module,
)
from scripts import review_response
from tests import helpers
from tests.helpers import NOW, OWNER, SHA_A, SHA_B, SHA_C, apply_command, contribution, policy
from tests.test_late_results import WORK, ci_snapshot, publication

T = datetime.fromisoformat("2026-11-23T09:00:00+00:00")
POLICY = policy()
UPSTREAM_PR = {"id": 9, "number": 9, "url": "https://github.com/example/proj/pull/9",
               "head_repository_id": 2, "head_ref": "riscv64", "head_sha": SHA_A,
               "base_ref": "main", "registered_by": OWNER}
REVIEW = {"review_ids": [77], "comment_ids": [], "conversation_comment_ids": [],
          "reviews": [{"id": 77, "body": "Please keep the aarch64 row."}], "comments": [],
          "conversation_comments": [], "inquiry_comment_ids": [],
          "inquiry_conversation_comment_ids": [], "inquiry_comments": [],
          "inquiry_conversation_comments": []}
INQUIRY = dict(REVIEW, review_ids=[], reviews=[], inquiry_comment_ids=[88],
               inquiry_comments=[{"id": 88, "body": "Why riscv64 @maintainer?",
                                  "url": "https://github.com/example/proj/pull/9#c88"}])
MERGE = {"merge_sha": "e" * 40, "merged_at": "2026-11-20T09:00:00+00:00", "target_ref": "main",
         "evidence_id": "merge-1"}
REVISION_TASK = dict(WORK, task="upstream_revision", dedupe_key="example--proj/12@0:upstream_revision")


def record(activity="waiting_ci_or_review", **fields):
    rec = contribution(phase="upstream_review", activity=activity, plan_evidence_id="plan-1",
                       scope_paths=["a"], scope_coverage_complete=True,
                       upstream_pr=copy.deepcopy(UPSTREAM_PR), **fields)
    schemas.validate("contribution", rec)
    return rec


def released_wait(**fields):
    rec = contribution(phase="release_wait", activity="idle", upstream_pr=copy.deepcopy(UPSTREAM_PR),
                       merge=dict(MERGE), target_contract_id=fields.pop("contract", None), **fields)
    schemas.validate("contribution", rec)
    return rec


def pull(head=SHA_A, state="open", merged=False):
    return {"id": 9, "number": 9, "state": state, "merged": merged,
            "merged_at": "2026-11-23T08:00:00Z" if merged else None,
            "merge_commit_sha": "e" * 40 if merged else None, "base_ref": "main",
            "base_repository_id": 1, "head_ref": "riscv64", "head_sha": head,
            "head_repository_id": 2}


def tick(rec, publications=(), *, verdict="pending", pr=None, branch=SHA_A, feedback=None,
         now=T, evidence=None, contracts=(), pypi=None, contains=None, github=None,
         audited=None, comments=(), slots=False, snap=None):
    evidence = dict(evidence or {})
    evidence.update({c["evidence_id"]: c for c in contracts})
    snapshot = tick_module.Snapshot({"c": copy.deepcopy(rec)}, {}, evidence, audited or {})
    reads = []

    def upstream_pull(_api, _record):
        reads.append("pull")
        return copy.deepcopy(pr or pull())

    head = {"head": branch, "tree": "t" * 40, "parents": [SHA_C]} if branch else None
    with mock.patch("pipeline.observe_ci.collect.branch_head", return_value=head), \
            mock.patch("pipeline.observe_ci.collect.upstream_pull", side_effect=upstream_pull), \
            mock.patch("pipeline.observe_ci.collect.upstream_review_feedback",
                       return_value=copy.deepcopy(feedback)), \
            mock.patch("pipeline.observe_ci.collect.development_review_feedback", return_value=None), \
            mock.patch("pipeline.observe_ci.collect.ci_snapshot",
                       return_value=snap or ci_snapshot((pr or pull())["head_sha"], verdict)), \
            mock.patch("pipeline.observe_ci.collect.pypi_project",
                       side_effect=lambda name: copy.deepcopy((pypi or {}).get(name))), \
            mock.patch("pipeline.observe_ci.collect.github_releases",
                       side_effect=lambda _api, _repo: _read(github)), \
            mock.patch("pipeline.observe_ci.collect.tag_contains",
                       side_effect=lambda _api, _repo, tag, _sha: (contains or {}).get(tag)), \
            mock.patch("pipeline.observe_ci.collect.release_contains",
                       side_effect=lambda _api, _repo, version, _sha: (contains or {}).get(version)), \
            contextlib.redirect_stderr(io.StringIO()), \
            (contextlib.nullcontext() if slots else helpers.no_allocation()):
        out = tick_module.tick(helpers.NoReadApi(), snapshot,
                             policy=POLICY, now=now,
                             publications=list(publications), comments=list(comments),
                             observe=True,
                             task_runs=[])
    out.reads = reads
    return out


def _read(github):
    """The GitHub releases a test serves, or the error it raises."""
    if isinstance(github, BaseException):
        raise github
    return copy.deepcopy(github or [])


def run_snapshot(*runs, head=SHA_A):
    """A CI snapshot of ``head`` from ``(run id, attempt, job id, conclusion)``
    tuples: one run with one required job each."""
    run_rows, jobs = [], {}
    for run_id, attempt, job_id, conclusion in runs:
        run_rows.append({"id": run_id, "head_sha": head, "run_attempt": attempt,
                         "status": "completed", "conclusion": conclusion, "workflow_id": 1,
                         "event": "pull_request", "path": ".github/workflows/lint.yml"})
        jobs[run_id] = [{"id": job_id, "run_id": run_id, "name": "Build - ubuntu-24.04-riscv (riscv64)",
                         "status": "completed", "conclusion": conclusion, "started_at": "x",
                         "labels": ["ubuntu-24.04-riscv"]}]
    return collect.CiSnapshot(repository={"id": 2, "full_name": "riseproject-upstreaming/proj"},
                              head_sha=head, runs=run_rows, jobs_by_run=jobs, artifacts_by_run={})


class StaticApi:
    """An API that serves fixed lists for the review reads of the upstream PR."""

    def __init__(self, reviews, comments, conversation):
        self.lists = {"reviews": reviews, "pulls/9/comments": comments,
                      "issues/9/comments": conversation}

    def paginate_all(self, path, **kwargs):
        if kwargs.get("report") is not None:
            kwargs["report"]["pages"] = 1
        return self.paginate(path)

    def paginate(self, path, **_kwargs):
        for key, items in self.lists.items():
            if f"/{key}" in path or (key == "reviews" and path.endswith("/reviews?per_page=100")):
                return copy.deepcopy(items)
        return []

    def get(self, _path, **_kwargs):
        return {"commit": {"committer": {"date": "2026-11-20T00:00:00Z"}}}


def published(rec, head, files=("a",), check="accepted", **fields):
    """The Result of a revision task whose worker run pushed ``head`` to
    `riscv64` over the recorded head, with the verdict of the checks made
    after the push."""
    out = dict(publication(rec, "pushed"), head=head, changed_files=list(files),
               check={"status": check} if check == "accepted"
               else {"status": "rejected", "stage": "scope", "reason": check}, **fields)
    out["task"] = dict(out["task"], expected_head=lifecycle.recorded_head(rec))
    return out


def final(output, rec):
    staged = [r for kind, r in output.staged if kind == "contributions"]
    return staged[-1] if staged else rec


def kinds(output):
    return [e["kind"] for kind, e in output.staged if kind == "events"]


def staged(output, kind):
    return [r for k, r in output.staged if k == kind]


class TestObservation(unittest.TestCase):
    """The observation matrix of upstream review, per state."""

    def test_waiting_ci_takes_one_row_per_observation(self):
        cases = {
            "merged": (dict(pr=pull(merged=True, state="closed")), ["record_merge"],
                       "release_wait.idle"),
            "closed": (dict(pr=pull(state="closed")), ["record_pr_closed_unmerged"],
                       "upstream_review.waiting_human"),
            "head moved": (dict(pr=pull(head=SHA_B), branch=SHA_B), ["record_head_change"],
                           "upstream_review.waiting_human"),
            "review": (dict(feedback=REVIEW, verdict="failed"), ["record_actionable_review"],
                       "upstream_review.fix_needed"),
            "explanation": (dict(feedback=INQUIRY, verdict="passed"), ["record_explanation"],
                            "upstream_review.waiting_ci_or_review"),
            "ci failed": (dict(verdict="failed"), ["record_upstream_ci_failure"],
                          "upstream_review.fix_needed"),
            "ci passed": (dict(verdict="passed"), [], "upstream_review.waiting_ci_or_review"),
            "ci pending": (dict(verdict="pending"), [], "upstream_review.waiting_ci_or_review"),
        }
        for name, (kwargs, verbs, state) in cases.items():
            with self.subTest(case=name):
                rec = record(last_ci_evidence_id=None)
                out = tick(rec, **kwargs)
                self.assertEqual(out.failures, [])
                self.assertEqual(kinds(out), verbs)
                after = final(out, rec)
                self.assertEqual(engine.state_key(after), state)
                self.assertFalse(after["paused"])

    def test_pending_ci_changes_no_contribution_on_consecutive_ticks(self):
        rec = record(last_ci_evidence_id=None)
        for _ in range(2):
            out = tick(rec, verdict="pending")
            self.assertEqual(staged(out, "contributions"), [])
            rec = final(out, rec)
        self.assertEqual(engine.state_key(rec), "upstream_review.waiting_ci_or_review")

    def test_the_rows_record_what_the_table_says(self):
        rec = record()
        merged = final(tick(rec, pr=pull(merged=True, state="closed")), rec)
        self.assertEqual(merged["merge"]["merge_sha"], "e" * 40)
        self.assertEqual(merged["merge"]["target_ref"], "main")
        out = tick(rec, pr=pull(merged=True, state="closed"))
        [ev] = staged(out, "evidence")
        self.assertEqual((ev["kind"], merged["merge"]["evidence_id"]), ("merge", ev["evidence_id"]))

        closed = final(tick(rec, pr=pull(state="closed")), rec)
        self.assertEqual(closed["pending_human_action"]["kind"], "pr_closed_unmerged")
        self.assertEqual(closed["revision"], rec["revision"])

        moved = final(tick(dict(rec, last_ci_evidence_id="ci-old"), pr=pull(head=SHA_B),
                           branch=SHA_B), rec)
        self.assertEqual((moved["upstream_pr"]["head_sha"], moved["revision"],
                          moved["last_ci_evidence_id"], moved["pending_human_action"]["kind"]),
                         (SHA_B, rec["revision"] + 1, None, "upstream_head_changed"))
        self.assertEqual(moved["fork"], rec["fork"])

        reviewed = final(tick(rec, feedback=REVIEW), rec)
        self.assertEqual(reviewed["revision"], rec["revision"] + 1)
        self.assertEqual(len(reviewed["pending_feedback_evidence_ids"]), 1)
        self.assertTrue(reviewed["pending_feedback_evidence_ids"][0].startswith("review-1-9-"))
        self.assertEqual(reviewed["processed_review_ids"], [77])

        explained = final(tick(rec, feedback=INQUIRY, verdict="passed"), rec)
        self.assertEqual((explained["revision"], explained["processed_review_comment_ids"]),
                         (rec["revision"], [88]))

        failed = final(tick(rec, verdict="failed"), rec)
        self.assertEqual((failed["last_ci_evidence_id"], failed["revision"]),
                         ("ci-2-777-1", rec["revision"]))

    def test_a_failure_is_recorded_once_per_head_and_run(self):
        rec = record(last_ci_evidence_id="ci-2-777-1")
        out = tick(rec, verdict="failed")
        self.assertEqual(kinds(out), [])
        self.assertEqual(engine.state_key(final(out, rec)), "upstream_review.waiting_ci_or_review")

    def test_feedback_from_outside_the_command_authority_is_not_recorded(self):
        def items(user):
            return ([{"id": 1, "body": "Please change this.", "commit_id": SHA_A,
                      "state": "CHANGES_REQUESTED", "user": dict(user)}],
                    [{"id": 2, "body": "Please rename it.", "commit_id": SHA_A, "path": "a",
                      "line": 1, "user": dict(user)}],
                    [{"id": 3, "body": "Please add a test.", "created_at": "2026-11-21T00:00:00Z",
                      "user": dict(user)}])
        rec = record()
        stranger = {"id": 999, "login": "maintainer"}
        self.assertIsNone(collect.upstream_review_feedback(StaticApi(*items(stranger)), rec,
                                                           [OWNER["id"]]))
        found = collect.upstream_review_feedback(StaticApi(*items(OWNER)), rec, [OWNER["id"]])
        self.assertEqual((found["review_ids"], found["comment_ids"],
                          found["conversation_comment_ids"]), ([1], [2], [3]))

    def test_a_rerun_of_the_failing_run_is_recorded_and_a_new_passing_run_is_not(self):
        rec = record(last_ci_evidence_id=None)
        first = run_snapshot((777, 1, 1, "failure"), (778, 1, 2, "success"))
        out = tick(rec, snap=first)
        self.assertEqual(kinds(out), ["record_upstream_ci_failure"])
        recorded = final(out, rec)
        self.assertEqual(recorded["last_ci_evidence_id"], "ci-2-778-1")
        store = {e["evidence_id"]: e for e in staged(out, "evidence")}
        # A new passing run has a higher id, and the failure is recorded.
        newer = run_snapshot((777, 1, 1, "failure"), (778, 1, 2, "success"),
                             (779, 1, 3, "success"))
        waiting = dict(recorded, activity="waiting_ci_or_review")
        again = tick(waiting, snap=newer, evidence=store)
        self.assertEqual(kinds(again), [])
        self.assertEqual(engine.state_key(final(again, waiting)), "upstream_review.waiting_ci_or_review")
        # A rerun of the failing run has new job ids and fails again: recorded
        # anew, while the newest run is still 778.
        rerun = run_snapshot((777, 2, 5, "failure"), (778, 1, 2, "success"))
        out = tick(waiting, snap=rerun, evidence=store)
        self.assertEqual(kinds(out), ["record_upstream_ci_failure"])
        self.assertEqual(final(out, waiting)["last_ci_evidence_id"], "ci-2-778-1")
        # Without the recorded evidence in the store the evidence ids are compared.
        out = tick(waiting, snap=first)
        self.assertEqual(kinds(out), [])

    def test_the_recorded_failure_is_judged_by_its_failing_jobs(self):
        def evidence(eid, head, *jobs):
            return {"evidence_id": eid, "kind": "ci", "ci": {"head_sha": head, "jobs": [
                {"job_id": job, "name": "build", "executed": True, "conclusion": conclusion}
                for job, conclusion in jobs]}}
        old = evidence("ci-2-778-1", SHA_A, (1, "failure"), (2, "success"))
        self.assertEqual(ci_evidence.failed_job_ids(old), frozenset({1}))
        self.assertEqual(ci_evidence.failed_job_ids(None), frozenset())
        self.assertEqual(ci_evidence.failed_job_ids({"kind": "review"}), frozenset())
        publish = evidence("x", SHA_A, (9, "failure"))
        publish["ci"]["jobs"][0]["name"] = "Publish to PyPI"
        self.assertEqual(ci_evidence.failed_job_ids(publish), frozenset())
        same = evidence("ci-2-779-1", SHA_A, (1, "failure"), (3, "success"))
        rerun = evidence("ci-2-778-1", SHA_A, (5, "failure"))
        other_head = evidence("ci-2-778-1", SHA_B, (1, "failure"))
        self.assertTrue(ci_evidence.failure_recorded(same, old))
        self.assertFalse(ci_evidence.failure_recorded(rerun, old))
        # Another head, a failure without a failing job, or no recorded evidence
        # fall back to the evidence ids.
        self.assertTrue(ci_evidence.failure_recorded(other_head, old))
        self.assertFalse(ci_evidence.failure_recorded(dict(other_head, evidence_id="z"), old))
        nameless = evidence("ci-2-778-1", SHA_A, (1, "success"))
        self.assertTrue(ci_evidence.failure_recorded(nameless, old))
        self.assertFalse(ci_evidence.failure_recorded(same, None))

    def test_a_merged_pr_is_recorded_without_its_branch(self):
        rec = record()
        out = tick(rec, pr=pull(merged=True, state="closed"), branch=None)
        self.assertEqual(kinds(out), ["record_merge"])

    def test_a_head_other_than_the_recorded_one_is_an_external_change(self):
        # Only the row that folds a Result records the head it put on
        # `riscv64`.
        rec = record()
        out = tick(rec, pr=pull(head=SHA_B), branch=SHA_B)
        self.assertEqual(kinds(out), ["record_head_change"])
        after = final(out, rec)
        self.assertEqual(after["pending_human_action"]["kind"], "upstream_head_changed")
        # The recorded head of upstream review is the upstream PR's; the fork
        # keeps the approved head of `riscv64-dev`.
        self.assertEqual(after["upstream_pr"]["head_sha"], SHA_B)
        self.assertEqual(after["fork"]["head_sha"], rec["fork"]["head_sha"])
        self.assertEqual(lifecycle.recorded_head(after), SHA_B)

    def test_states_without_an_observation_row_are_not_read(self):
        for rec in (record("fix_needed"), record("agent_running", active_task=dict(REVISION_TASK))):
            with self.subTest(state=engine.state_key(rec)):
                out = tick(rec, pr=pull(merged=True, state="closed"), verdict="failed",
                           feedback=REVIEW)
                self.assertEqual(out.reads, [])
                self.assertNotIn("record_merge", kinds(out))
                self.assertEqual(engine.state_key(final(out, rec)), engine.state_key(rec))

    def test_a_closed_pr_is_resumed_only_once_it_is_open_again(self):
        rec = final(tick(record(), pr=pull(state="closed")), record())
        resume = f'/upstreaming resume revision={rec["revision"]} reason="reopened"'
        out = tick(rec, pr=pull(state="closed"),
                   comments=[{"issue_number": 12, "comment": {"id": 900, "body": resume,
                                                              "user": dict(OWNER)}}])
        self.assertEqual(out.reads, ["pull"])
        self.assertNotIn("resume_upstream_review", kinds(out))
        self.assertEqual(engine.state_key(final(out, rec)), "upstream_review.waiting_human")
        out = tick(rec, pr=pull(),
                   comments=[{"issue_number": 12, "comment": {"id": 901, "body": resume,
                                                              "user": dict(OWNER)}}])
        self.assertIn("resume_upstream_review", kinds(out))
        self.assertEqual(engine.state_key(final(out, rec)), "upstream_review.waiting_ci_or_review")

    def test_a_closed_pr_merged_since_is_recorded_without_a_resume(self):
        rec = final(tick(record(), pr=pull(state="closed")), record())
        out = tick(rec, pr=pull(state="closed", merged=True))
        self.assertEqual(kinds(out), ["record_merge"])
        merged = final(out, rec)
        self.assertEqual(engine.state_key(merged), "release_wait.idle")
        self.assertIsNone(merged["pending_human_action"])

    def test_a_pr_merged_while_waiting_for_a_human_is_recorded(self):
        for kind in ("answer_reviewer", "answer_question", "task_failed", "upstream_head_changed"):
            pending = {"kind": kind, "requested_at": NOW, "reminded_at": None,
                       "escalated_at": None, "counter": None}
            rec = record("waiting_human", pending_human_action=pending,
                         pending_feedback_evidence_ids=["review-1"])
            with self.subTest(pending=kind):
                out = tick(rec, pr=pull(state="open"))
                self.assertEqual(out.reads, ["pull"])
                self.assertEqual(kinds(out), [])
                self.assertEqual(engine.state_key(final(out, rec)), "upstream_review.waiting_human")
                out = tick(rec, pr=pull(state="closed", merged=True))
                self.assertEqual(kinds(out), ["record_merge"])
                merged = final(out, rec)
                self.assertEqual(engine.state_key(merged), "release_wait.idle")
                self.assertIsNone(merged["pending_human_action"])
                self.assertEqual(merged["pending_feedback_evidence_ids"], ["review-1"])
                self.assertEqual(merged["merge"]["merge_sha"], pull(merged=True)["merge_commit_sha"])

    def test_a_failed_read_for_a_resume_holds_no_other_command_back(self):
        parked = contribution(phase="parked", activity="idle", parked_reason="x",
                              previous_phase="upstream_review",
                              upstream_pr=copy.deepcopy(UPSTREAM_PR))
        snapshot = tick_module.Snapshot({"c": copy.deepcopy(parked)}, {}, {})
        abandon = {"issue_number": 12, "comment": {"id": 902, "user": dict(OWNER),
                                                   "body": '/upstreaming abandon reason="gone"'}}
        with mock.patch("pipeline.observe_ci.collect.upstream_pull",
                        side_effect=collect.CollectError("GET pulls/9: HTTP 404")), \
                contextlib.redirect_stderr(io.StringIO()):
            out = tick_module.tick(helpers.NoReadApi(), snapshot, policy=POLICY, now=T, publications=[],
                                 comments=[abandon],
                                 observe=True, task_runs=[])
        self.assertEqual(out.failures, [])
        self.assertEqual(kinds(out), ["abandon"])

    def test_the_resume_and_refresh_facts_follow_the_observed_pr(self):
        closed = record("waiting_human", pending_human_action={
            "kind": "pr_closed_unmerged", "requested_at": NOW, "reminded_at": None,
            "escalated_at": None, "counter": None})
        body = commands.parse(f'/upstreaming resume revision={closed["revision"]} reason="r"')
        self.assertFalse(apply_command(closed, body, upstream_pr={"state": "closed"}).accepted)
        self.assertFalse(apply_command(closed, body).accepted)
        self.assertTrue(apply_command(closed, body, upstream_pr={"state": "open"}).accepted)
        merged = apply_command(closed, body, upstream_pr={"state": "closed", "merged": True})
        self.assertTrue(merged.accepted, merged.reason)
        self.assertEqual(engine.state_key(merged.record), "upstream_review.waiting_ci_or_review")
        parked = contribution(phase="parked", activity="idle", parked_reason="x",
                              previous_phase="upstream_review",
                              upstream_pr=copy.deepcopy(UPSTREAM_PR))
        body = commands.parse(f'/upstreaming refresh revision={parked["revision"]} reason="r"')
        self.assertFalse(apply_command(parked, body).accepted)
        self.assertFalse(apply_command(parked, body, upstream_pr={"state": "open"}).accepted)
        out = apply_command(parked, body, upstream_pr={"state": "closed", "merged": False})
        self.assertTrue(out.accepted, out.reason)
        self.assertEqual(engine.state_key(out.record), "queued.idle")


class TestRevisionResults(unittest.TestCase):
    """Every Result of a revision task takes a row of `upstream_review.agent_running`."""

    def running(self, **fields):
        fields.setdefault("active_task", dict(REVISION_TASK,
                                              feedback_evidence_ids=["review-old"]))
        return record("agent_running", pending_feedback_evidence_ids=["review-old", "review-new"],
                      **fields)

    def test_each_publisher_result_takes_its_row(self):
        expected = {
            "published": ("record_pushed_revision", "upstream_review.waiting_ci_or_review", True),
            "pushed_rejected": ("reject_pushed_revision", "upstream_review.fix_needed", True),
            # A push that did not land leaves the task without a usable Result.
            "uncertain": ("allocate_task_retry", "upstream_review.agent_running", True),
            "push_failed": ("allocate_task_retry", "upstream_review.agent_running", True),
            "no_change": ("require_reviewer_answer", "upstream_review.waiting_human", False),
            "proposal": ("reject_patch_proposal", "upstream_review.fix_needed", True),
            "rejected_validation": ("reject_patch_proposal", "upstream_review.fix_needed", True),
            "rejected_stale": ("reject_patch_proposal", "upstream_review.fix_needed", True),
            "worker_blocked": ("reject_patch_proposal", "upstream_review.fix_needed", True),
            "infra_error": ("allocate_task_retry", "upstream_review.agent_running", True),
        }
        for name, (verb, state, bumped) in expected.items():
            with self.subTest(result=name):
                rec = self.running()
                result = (published(rec, SHA_B) if name == "published"
                          else published(rec, SHA_B, check="outside the scope")
                          if name == "pushed_rejected" else publication(rec, name))
                at = SHA_B if name in ("published", "pushed_rejected") else SHA_A
                out = tick(rec, [result], pr=pull(head=at), branch=at)
                self.assertEqual(out.failures, [])
                self.assertEqual(kinds(out)[0], verb)
                after = final(out, rec)
                self.assertEqual(engine.state_key(after), state)
                self.assertEqual(after["revision"], rec["revision"] + bumped)
                self.assertEqual(after["active_task"] is None, verb != "allocate_task_retry")
                if verb == "reject_pushed_revision":
                    # The pushed head is recorded: it is no external change.
                    self.assertEqual(after["upstream_pr"]["head_sha"], SHA_B)
                if verb == "record_pushed_revision":
                    # Exactly the feedback the task carried is answered.
                    self.assertEqual(after["pending_feedback_evidence_ids"], ["review-new"])
                else:
                    self.assertEqual(after["pending_feedback_evidence_ids"],
                                     ["review-old", "review-new"])
                if verb == "require_reviewer_answer":
                    self.assertEqual(after["pending_human_action"]["kind"], "answer_reviewer")

    def test_a_branch_that_moved_is_recorded_and_the_revision_starts_again(self):
        """No state of upstream review observes the branch while a task is
        due or running: the fold of a stale Result records the head the
        controller reads, wherever the branch moved, and charges nothing, so
        the next revision starts from it instead of being stale again."""
        rec = self.running()
        started = lifecycle.recorded_head(rec)
        stale = publication(rec, "rejected_stale")
        stale["task"] = dict(stale["task"], expected_head=started)
        elsewhere = dict(published(rec, SHA_B), head=SHA_C)
        for name, result in (("stale before the push", stale), ("pushed elsewhere", elsewhere)):
            with self.subTest(result=name):
                out = tick(rec, [result], pr=pull(head=SHA_B), branch=SHA_B)
                self.assertEqual((out.failures, kinds(out)[0]), ([], "replan_revision"))
                after = final(out, rec)
                self.assertEqual((engine.state_key(after), after["upstream_pr"]["head_sha"],
                                  after["active_task"], after["revision"]),
                                 ("upstream_review.fix_needed", SHA_B, None, rec["revision"] + 1))
                # Nothing is charged, and the pending feedback is kept.
                self.assertEqual(after["budget"], rec["budget"])
                self.assertEqual(after["pending_feedback_evidence_ids"],
                                 rec["pending_feedback_evidence_ids"])
                event = [e for kind, e in out.staged if kind == "events"][0]
                self.assertEqual((event["details"]["head"], event["details"]["previous_head"]),
                                 (SHA_B, started))
                # The attempt is recorded for the later tasks, never as the
                # report of a head on the branch.
                [attempt] = [e for kind, e in out.staged
                             if kind == "evidence" and e["kind"] == "worker_report"]
                self.assertEqual(attempt["data"]["verb"], "replan_revision")
                self.assertIsNone(attempt["data"]["head_after"])
                self.assertNotIn("head_candidate", attempt["data"])
        # A stale Result whose branch is at the recorded head moved nothing.
        out = tick(rec, [stale], pr=pull(head=started), branch=started)
        self.assertEqual(kinds(out)[0], "reject_patch_proposal")
        # A failed push that landed is a pushed head whose checks did not run.
        failed = dict(published(rec, SHA_B), status="push_failed", reason="HTTP 502")
        del failed["check"]
        out = tick(rec, [failed], pr=pull(head=SHA_B), branch=SHA_B)
        self.assertEqual(kinds(out)[0], "reject_pushed_revision")
        self.assertEqual(final(out, rec)["upstream_pr"]["head_sha"], SHA_B)

    def test_no_change_of_a_ci_revision_asks_a_human(self):
        rec = record("agent_running", last_ci_evidence_id="ci-2-777-1",
                     pending_feedback_evidence_ids=[],
                     active_task=dict(REVISION_TASK, feedback_evidence_ids=[]))
        out = tick(rec, [publication(rec, "no_change")])
        self.assertEqual(kinds(out)[0], "require_reviewer_answer")
        waiting = final(out, rec)
        self.assertEqual(engine.state_key(waiting), "upstream_review.waiting_human")
        self.assertEqual(waiting["pending_human_action"]["kind"], "answer_reviewer")
        resume = f'/upstreaming resume revision={waiting["revision"]} reason="judged"'
        out = tick(waiting, comments=[{"issue_number": 12, "comment": {
            "id": 910, "body": resume, "user": dict(OWNER)}}])
        self.assertEqual(kinds(out), ["resume_upstream_review"])
        resumed = final(out, waiting)
        self.assertEqual((engine.state_key(resumed), resumed["last_ci_evidence_id"]),
                         ("upstream_review.waiting_ci_or_review", "ci-2-777-1"))
        # The same failing run is not recorded again, so no revision is requested.
        out = tick(resumed, verdict="failed")
        self.assertEqual(kinds(out), [])

    def test_the_published_head_is_recorded_by_the_row(self):
        rec = self.running()
        # In the tick that folds it, the upstream PR is already at the head.
        out = tick(rec, [published(rec, SHA_B)], pr=pull(head=SHA_B), branch=SHA_B)
        self.assertEqual(out.failures, [])
        self.assertEqual(kinds(out), ["record_pushed_revision"])
        event = staged(out, "events")[0]
        self.assertEqual((event["details"]["head"], event["details"]["previous_head"]),
                         (SHA_B, SHA_A))
        self.assertTrue(event["revision_bumped"])
        after = final(out, rec)
        self.assertEqual((after["upstream_pr"]["head_sha"], after["revision"]),
                         (SHA_B, rec["revision"] + 1))
        # The published head is not a head change: its CI is read.
        out = tick(after, pr=pull(head=SHA_B), branch=SHA_B, verdict="failed")
        self.assertEqual(kinds(out), ["record_upstream_ci_failure"])
        failed = final(out, after)
        self.assertEqual((failed["upstream_pr"]["head_sha"], failed["revision"]),
                         (SHA_B, after["revision"]))
        # A push by someone else after it still is.
        out = tick(after, pr=pull(head=SHA_C), branch=SHA_C)
        self.assertEqual(kinds(out), ["record_head_change"])
        self.assertEqual(engine.state_key(final(out, after)), "upstream_review.waiting_human")

    def test_the_next_revision_task_has_a_fresh_id(self):
        rec = self.running()
        after = final(tick(rec, [published(rec, SHA_B)], pr=pull(head=SHA_B), branch=SHA_B), rec)
        failed = tick(after, pr=pull(head=SHA_B), branch=SHA_B, verdict="failed")
        due = final(failed, after)
        evidence = {e["evidence_id"]: e for e in staged(failed, "evidence")}
        out = tick(due, pr=pull(head=SHA_B), branch=SHA_B, evidence=evidence, slots=True)
        self.assertEqual(kinds(out), ["request_upstream_revision"])
        work = final(out, due)["active_task"]
        self.assertEqual(work["revision"], rec["revision"] + 1)
        self.assertNotEqual(work["dedupe_key"], rec["active_task"]["dedupe_key"])
        self.assertNotIn("allocate_task_retry", kinds(out))


    def test_a_published_revision_extends_the_scope_only_outside_it(self):
        for files, expected in ((["a"], ["a"]), (["a", "b", "b"], ["a", "b"])):
            with self.subTest(files=files):
                rec = dict(self.running(), scope_paths=["a"])
                result = published(rec, SHA_B, files=files)
                out = tick(rec, [result], pr=pull(head=SHA_B), branch=SHA_B)
                self.assertEqual(kinds(out)[0], "record_pushed_revision")
                self.assertEqual(final(out, rec)["scope_paths"], expected)


    def test_the_answer_to_the_reviewer_is_resumed_without_task(self):
        rec = final(tick(self.running(), [publication(self.running(), "no_change")]),
                    self.running())
        out = apply_command(rec, commands.parse(
            f'/upstreaming resume revision={rec["revision"]} reason="answered"'))
        self.assertTrue(out.accepted, out.reason)
        self.assertEqual(engine.state_key(out.record), "upstream_review.waiting_ci_or_review")
        self.assertEqual(out.record["pending_feedback_evidence_ids"], [])
        self.assertIsNone(out.record["active_task"])


    def waiting(self, kind):
        return record("waiting_human", pending_feedback_evidence_ids=["review-1"],
                      pending_human_action={"kind": kind, "requested_at": NOW,
                                            "reminded_at": None, "escalated_at": None,
                                            "counter": None})

    def resumed(self, rec):
        body = f'/upstreaming resume revision={rec["revision"]} reason="answered"'
        return tick(rec, comments=[{"issue_number": 12, "comment": {
            "id": 903, "body": body, "user": dict(OWNER)}}])

    def test_the_resume_after_an_answered_reviewer_clears_the_feedback(self):
        """`resume_upstream_review` is the one resume that clears the
        pending feedback: a human answered it, so no revision task carries
        it again; the review stays fenced, so nothing is requested next."""
        rec = dict(self.waiting("answer_reviewer"), processed_review_ids=[77])
        out = self.resumed(rec)
        self.assertEqual(kinds(out), ["resume_upstream_review"])
        after = final(out, rec)
        self.assertEqual((engine.state_key(after), after["revision"],
                          after["pending_feedback_evidence_ids"], after["active_task"]),
                         ("upstream_review.waiting_ci_or_review", rec["revision"] + 1, [], None))
        # The review stays fenced, so the collector reads nothing new and no
        # task is requested for it.
        self.assertEqual(after["processed_review_ids"], [77])
        again = tick(after, slots=True)
        self.assertEqual(kinds(again), [])
        self.assertEqual(engine.state_key(final(again, after)), "upstream_review.waiting_ci_or_review")

    def test_a_resume_that_requests_task_again_keeps_the_feedback(self):
        rec = self.waiting("task_failed")
        out = self.resumed(rec)
        self.assertEqual(kinds(out), ["resume_upstream_revision"])
        after = final(out, rec)
        self.assertEqual((engine.state_key(after), after["pending_feedback_evidence_ids"]),
                         ("upstream_review.fix_needed", ["review-1"]))
        work = final(tick(after, slots=True), after)
        self.assertEqual(work["active_task"]["task"], "upstream_revision")
        self.assertEqual(work["active_task"]["feedback_evidence_ids"], ["review-1"])

    def test_only_published_results_and_the_answered_review_clear_feedback(self):
        self.assertEqual(lifecycle.check_table(POLICY), [])
        self.assertEqual(lifecycle.FEEDBACK_ANSWERED_BY, ("resume_upstream_review",))
        clearing = {e.verb for e in lifecycle.table_edges()
                    if "pending_feedback_evidence_ids" in e.transition.effects.clears}
        resumes = {verb for verb in clearing if verb.startswith("resume")}
        self.assertEqual(resumes, {"resume_upstream_review"})


class TestRevisionWork(unittest.TestCase):
    """A revision task is allocated and exhausted by the rows of
    `upstream_review.fix_needed`; nothing parks without a command."""

    def test_a_revision_charges_task_total_only_whatever_drives_it(self):
        rec = record("waiting_ci_or_review")
        failed = tick(rec, verdict="failed")
        observed = final(failed, rec)
        self.assertEqual(engine.state_key(observed), "upstream_review.fix_needed")
        evidence = {e["evidence_id"]: e for e in staged(failed, "evidence")}
        out = tick(observed, evidence=evidence, slots=True)
        self.assertIn("request_upstream_revision", kinds(out))
        after = final(out, observed)
        self.assertEqual(after["active_task"]["task"], "upstream_revision")
        # The failing job has no count of its own.
        self.assertEqual(after["budget"], dict(observed["budget"], attempts_used=1))
        [request] = [e for e in staged(out, "events")
                     if e["kind"] == "request_upstream_revision"]
        self.assertEqual(request["details"]["charged"], ["task_total"])

        reviewed = final(tick(rec, feedback=REVIEW), rec)
        out = tick(reviewed, slots=True)
        self.assertIn("request_review_revision", kinds(out))
        after = final(out, reviewed)
        self.assertEqual(after["active_task"]["feedback_evidence_ids"],
                         reviewed["pending_feedback_evidence_ids"])
        self.assertEqual(after["budget"], dict(reviewed["budget"], attempts_used=1))

    def test_exhaustion_waits_for_a_human_and_never_parks(self):
        limit = lifecycle.budget_limit("failed_tasks", POLICY)
        reviewed = record("fix_needed", pending_feedback_evidence_ids=["review-1"])
        reviewed["budget"] = dict(reviewed["budget"], failed_tasks=limit)
        out = tick(reviewed)
        self.assertEqual(kinds(out), ["exhaust_failed_tasks"])
        after = final(out, reviewed)
        self.assertEqual(engine.state_key(after), "upstream_review.waiting_human")
        self.assertEqual(after["pending_human_action"]["counter"], "failed_tasks")

    def test_exhaustion_names_task_total_first_and_each_resume_restarts_one(self):
        """Where a revision is due, a spent `task_total` is named before a
        spent `failed_tasks` (`exhaust_task_total`, then
        `exhaust_failed_tasks`), and each resume starts only the counter the
        wait names again."""
        rec = record("waiting_ci_or_review")
        failed = tick(rec, verdict="failed")
        observed = final(failed, rec)
        evidence = {e["evidence_id"]: e for e in staged(failed, "evidence")}
        limits = {name: lifecycle.budget_limit(name, POLICY)
                  for name in ("task_total", "failed_tasks")}
        fields = {"task_total": {"attempts_used": limits["task_total"]},
                  "failed_tasks": {"failed_tasks": limits["failed_tasks"]}}
        actions = {"task_total": "task_budget_exhausted",
                   "failed_tasks": "repair_budget_exhausted"}

        def spent(*names):
            out = copy.deepcopy(observed)
            for name in names:
                out["budget"].update(copy.deepcopy(fields[name]))
            return out

        def exhaust(rec, counter):
            out = tick(rec, evidence=evidence)
            self.assertEqual(kinds(out), [f"exhaust_{counter}"])
            event = staged(out, "events")[0]
            return final(out, rec), event

        for names, first in ((("task_total", "failed_tasks"), "task_total"),
                             (("task_total",), "task_total"),
                             (("failed_tasks",), "failed_tasks")):
            with self.subTest(spent=names):
                after, event = exhaust(spent(*names), first)
                self.assertEqual(engine.state_key(after), "upstream_review.waiting_human")
                self.assertEqual((after["pending_human_action"]["kind"],
                                  after["pending_human_action"]["counter"]),
                                 (actions[first], first))
                self.assertEqual((event["details"]["counter"], event["details"]["count"],
                                  event["details"]["limit"]),
                                 (first, limits[first], limits[first]))

        after, _event = exhaust(spent("task_total", "failed_tasks"), "task_total")
        out = apply_command(after, commands.parse(
            f'/upstreaming resume revision={after["revision"]} reason="go"'))
        self.assertTrue(out.accepted, out.reason)
        self.assertEqual(engine.state_key(out.record), "upstream_review.fix_needed")
        self.assertEqual(out.record["budget"]["attempts_used"], 0)
        self.assertEqual(out.record["budget"]["failed_tasks"], limits["failed_tasks"])
        again, _event = exhaust(out.record, "failed_tasks")
        self.assertEqual(again["pending_human_action"]["counter"], "failed_tasks")
        out = apply_command(again, commands.parse(
            f'/upstreaming resume revision={again["revision"]} reason="go"'))
        self.assertTrue(out.accepted, out.reason)
        self.assertEqual(out.record["budget"]["failed_tasks"], 0)
        requested = tick(out.record, evidence=evidence, slots=True)
        self.assertIn("request_upstream_revision", kinds(requested))

    def test_passing_tests_on_the_upstream_pr_head_start_failed_tasks_again(self):
        """`record_upstream_ci_pass`: taken once, while the counter holds a
        count; the state, the revision and the CI evidence are kept."""
        rec = record("waiting_ci_or_review")
        rec["budget"] = dict(rec["budget"], failed_tasks=2)
        out = tick(rec, verdict="passed")
        self.assertEqual(kinds(out), ["record_upstream_ci_pass"])
        after = final(out, rec)
        self.assertEqual((engine.state_key(after), after["revision"],
                          after["last_ci_evidence_id"]),
                         ("upstream_review.waiting_ci_or_review", rec["revision"],
                          rec["last_ci_evidence_id"]))
        self.assertEqual(after["budget"], dict(rec["budget"], failed_tasks=0))
        self.assertEqual(kinds(tick(after, verdict="passed")), [])
        # Tests that fail, or are pending, start nothing again.
        self.assertNotIn("record_upstream_ci_pass", kinds(tick(rec, verdict="pending")))
        failed = tick(rec, verdict="failed")
        self.assertNotIn("record_upstream_ci_pass", kinds(failed))
        self.assertEqual(final(failed, rec)["budget"]["failed_tasks"], 2)

    def test_no_park_from_upstream_review_without_a_command(self):
        for edge in lifecycle.table_edges():
            if lifecycle.state_phase(edge.source) == "upstream_review" \
                    and edge.target == "parked.idle":
                self.assertEqual(edge.transition.trigger, lifecycle.Trigger.COMMAND)
        park = commands.parse('/upstreaming park reason="x"')
        for activity in ("waiting_ci_or_review", "fix_needed", "agent_running"):
            with self.subTest(state=activity):
                out = apply_command(record(activity), park)
                self.assertFalse(out.accepted)
        waiting = record("waiting_human", pending_human_action={
            "kind": "answer_reviewer", "requested_at": NOW, "reminded_at": None,
            "escalated_at": None, "counter": None})
        self.assertTrue(apply_command(waiting, park).accepted)
        # Ticks over every observation and Result never park.
        for rec in (record(), record("fix_needed"), record("agent_running",
                                                           active_task=dict(REVISION_TASK))):
            for kwargs in (dict(verdict="failed"), dict(pr=pull(state="closed")),
                           dict(feedback=REVIEW), dict(pr=pull(head=SHA_B), branch=SHA_B)):
                pubs = [publication(rec, "rejected_validation")] if rec["active_task"] else []
                with self.subTest(state=engine.state_key(rec), **{k: str(v)[:20] for k, v in kwargs.items()}):
                    after = final(tick(rec, pubs, **kwargs), rec)
                    self.assertNotEqual(after["phase"], "parked")


class TestRelease(unittest.TestCase):
    CONTRACT = {"schema_version": 1, "evidence_id": "contract-1", "kind": "target_contract",
                "data": {"distributions": ["proj"],
                         "release_rows": [{"interpreter": "cp312", "abi": "cp312",
                                           "libc": "manylinux", "floor": [2, 39]}]}}

    def pypi(self, *files):
        return {"proj": {"releases": {"1.1.0": [
            {"filename": name, "yanked": False, "digests": {"sha256": "0" * 64},
             "upload_time_iso_8601": "2026-11-22T00:00:00Z"} for name in files]}}}

    def test_a_named_contract_without_rows_needs_an_operator(self):
        bare = {"schema_version": 1, "evidence_id": "contract-2", "kind": "target_contract",
                "data": {"distributions": ["proj"]}}
        rec = released_wait(contract="contract-2")
        out = tick(rec, contracts=[bare])
        self.assertEqual(kinds(out), ["require_release_intervention"])
        after = final(out, rec)
        self.assertEqual((engine.state_key(after), after["pending_human_action"]["kind"]),
                         ("release_wait.waiting_human", release.CONTRACT_MISSING))
        resumed = apply_command(after, commands.parse(
            f'/upstreaming resume revision={after["revision"]} reason="contract recorded"'))
        self.assertTrue(resumed.accepted, resumed.reason)
        self.assertEqual(engine.state_key(resumed.record), "release_wait.idle")

    def test_an_unknown_distribution_needs_an_operator(self):
        rec = released_wait(contract="contract-1")
        out = tick(rec, contracts=[self.CONTRACT], pypi={})
        self.assertEqual(final(out, rec)["pending_human_action"]["kind"],
                         release.DISTRIBUTION_MISSING)

    def test_incomplete_coverage_is_recorded_once_and_read_every_run(self):
        rec = released_wait(contract="contract-1")
        pypi = self.pypi("proj-1.1.0-cp312-cp312-manylinux_2_39_x86_64.whl")
        out = tick(rec, contracts=[self.CONTRACT], pypi=pypi, contains={"1.1.0": True})
        self.assertEqual(kinds(out), ["record_release_incomplete"])
        self.assertEqual(staged(out, "contributions"), [])
        after = final(out, rec)
        self.assertEqual(engine.state_key(after), "release_wait.idle")
        key = staged(out, "events")[0]["details"]["observation_key"]
        # Read on every run; recorded once per observation.
        self.assertEqual(kinds(tick(after, contracts=[self.CONTRACT], pypi=pypi,
                                    contains={"1.1.0": True},
                                    audited={rec["contribution_id"]: {key}})), [])
        again = tick(after, contracts=[self.CONTRACT], pypi=pypi, contains={"1.1.0": True},
                     audited={rec["contribution_id"]: {key}})
        self.assertEqual(staged(again, "contributions"), [])

    def test_a_release_without_the_merge_is_incomplete(self):
        rec = released_wait(contract="contract-1")
        pypi = self.pypi("proj-1.1.0-cp312-cp312-manylinux_2_39_riscv64.whl")
        for contains in ({"1.1.0": False}, {}):
            out = tick(rec, contracts=[self.CONTRACT], pypi=pypi, contains=contains)
            self.assertEqual(kinds(out), ["record_release_incomplete"])

    def test_verified_coverage_releases(self):
        rec = released_wait(contract="contract-1")
        pypi = self.pypi("proj-1.1.0-cp312-cp312-manylinux_2_39_riscv64.whl")
        out = tick(rec, contracts=[self.CONTRACT], pypi=pypi, contains={"1.1.0": True})
        self.assertEqual(kinds(out), ["verify_release"])
        after = final(out, rec)
        self.assertEqual(engine.state_key(after), "released.idle")
        [ev] = [e for e in staged(out, "evidence") if e["kind"] == "release_acceptance"]
        self.assertEqual(after["release_acceptance"]["evidence_id"], ev["evidence_id"])
        self.assertTrue(after["release_acceptance"]["complete"])

    def test_a_release_uploaded_before_the_merge_is_not_a_candidate(self):
        contract = release.acceptance_contract(self.CONTRACT)
        pypi = self.pypi("proj-1.1.0-cp312-cp312-manylinux_2_39_riscv64.whl")
        merge = dict(MERGE, merged_at="2026-11-22T12:00:00+00:00")
        decision = release.decide(contract, merge=merge, pypi=pypi, contains=lambda v: True)
        self.assertEqual(decision.verb, "record_release_incomplete")


class TestGithubRelease(unittest.TestCase):
    """A contribution that names no target contract waits for the first GitHub
    release of its upstream repository that contains the merge."""

    def gh(self, tag, *assets, published="2026-11-24T00:00:00Z", prerelease=False):
        return {"tag": tag, "url": f"https://github.com/o/r/releases/tag/{tag}",
                "published_at": published, "prerelease": prerelease, "assets": list(assets)}

    def run_tick(self, releases, contains, **kwargs):
        rec = released_wait(distributions=[])
        return rec, tick(rec, github=releases, contains=contains, **kwargs)

    def test_no_release_yet_stays_idle_without_a_human_wait(self):
        for releases in ([], [self.gh("v1.0.0", "x_linux_riscv64.tgz",
                                       published="2026-11-19T00:00:00Z")]):
            rec, out = self.run_tick(releases, {"v1.0.0": True})
            self.assertEqual(kinds(out), [])
            self.assertEqual(staged(out, "contributions"), [])
            self.assertEqual(staged(out, "events"), [])
            self.assertEqual(engine.state_key(final(out, rec)), "release_wait.idle")
            self.assertIsNone(final(out, rec)["pending_human_action"])

    def test_a_release_with_a_linux_riscv64_asset_is_verified(self):
        rec, out = self.run_tick([self.gh("v1.1.0", "widget_1.1.0_Linux_RISCV64.tar.gz")],
                                 {"v1.1.0": True})
        self.assertEqual(kinds(out), ["verify_release"])
        after = final(out, rec)
        self.assertEqual(engine.state_key(after), "released.idle")
        [ev] = [e for e in staged(out, "evidence") if e["kind"] == "release_acceptance"]
        self.assertEqual(after["release_acceptance"]["evidence_id"], ev["evidence_id"])
        self.assertEqual(ev["data"]["channel"], "github_release")
        self.assertEqual(ev["data"]["releases"], {"example/proj": "v1.1.0"})
        self.assertEqual(ev["data"]["assets"], ["widget_1.1.0_Linux_RISCV64.tar.gz"])

    def test_a_release_without_such_an_asset_is_incomplete_once(self):
        releases = [self.gh("v1.1.0", "x_linux_amd64.tgz", "x_darwin_riscv64.tgz",
                            "riscv64.sha256")]
        rec, out = self.run_tick(releases, {"v1.1.0": True})
        self.assertEqual(kinds(out), ["record_release_incomplete"])
        self.assertEqual(engine.state_key(final(out, rec)), "release_wait.idle")
        key = staged(out, "events")[0]["details"]["observation_key"]
        again = tick(rec, github=releases, contains={"v1.1.0": True},
                     audited={rec["contribution_id"]: {key}})
        self.assertEqual(kinds(again), [])

    def test_a_tag_that_predates_the_merge_is_ignored(self):
        # Published after the merge, but its tag does not contain it.
        rec, out = self.run_tick([self.gh("v0.9.1", "x_linux_riscv64.tgz")], {"v0.9.1": False})
        self.assertEqual(kinds(out), [])
        # Contains it, but was published before it.
        rec, out = self.run_tick([self.gh("v1.0.0", "x_linux_riscv64.tgz",
                                          published="2026-11-19T00:00:00Z")], {"v1.0.0": True})
        self.assertEqual(kinds(out), [])

    def test_a_release_without_the_asset_does_not_block_a_newer_one(self):
        lacking = self.gh("v1.1.0", "x_linux_amd64.tgz", published="2026-11-25T00:00:00Z")
        newer = self.gh("v1.2.0", "x_linux_riscv64.tgz", published="2026-11-26T00:00:00Z")
        old = self.gh("v1.0.1", "x_linux_riscv64.tgz", published="2026-11-24T00:00:00Z")
        contains = {"v1.2.0": True, "v1.1.0": True, "v1.0.1": False}
        # Only the release without the asset exists: incomplete, once.
        rec, out = self.run_tick([lacking, old], contains)
        self.assertEqual(kinds(out), ["record_release_incomplete"])
        self.assertIn("v1.1.0", staged(out, "events")[0]["details"]["incomplete"])
        key = staged(out, "events")[0]["details"]["observation_key"]
        self.assertEqual(kinds(tick(rec, github=[lacking, old], contains=contains,
                                    audited={rec["contribution_id"]: {key}})), [])
        # A newer release with the asset verifies; the one before it is not a blocker.
        rec, out = self.run_tick([newer, lacking, old], contains)
        self.assertEqual(kinds(out), ["verify_release"])
        [ev] = [e for e in staged(out, "evidence") if e["kind"] == "release_acceptance"]
        self.assertEqual(ev["data"]["releases"], {"example/proj": "v1.2.0"})
        # A newer release without the asset is a new observation.
        also = self.gh("v1.3.0", "x_darwin_arm64.tgz", published="2026-11-27T00:00:00Z")
        rec, out = self.run_tick([also, lacking], dict(contains, **{"v1.3.0": True}),
                                 audited={"example--proj/12": {key}})
        self.assertEqual(kinds(out), ["record_release_incomplete"])
        self.assertIn("v1.1.0, v1.3.0", staged(out, "events")[0]["details"]["incomplete"])

    def test_prereleases_count_only_when_no_stable_release_exists(self):
        pre = self.gh("v2.0.0-rc1", "x_linux_riscv64.tgz", prerelease=True)
        stable = self.gh("v0.1.0", "x_linux_amd64.tgz", published="2026-11-01T00:00:00Z")
        rec, out = self.run_tick([pre, stable], {"v2.0.0-rc1": True})
        self.assertEqual(kinds(out), [])
        rec, out = self.run_tick([pre], {"v2.0.0-rc1": True})
        self.assertEqual(kinds(out), ["verify_release"])

    def test_the_matching_rule_is_the_lowercase_name(self):
        for name, ok in (("a_linux_riscv64.tgz", True), ("A-LINUX-RISCV64.zip", True),
                         ("riscv64-unknown-linux-gnu.tar.xz", True), ("a_linux_riscv.tgz", False),
                         ("a_windows_riscv64.zip", False), ("linux.tgz", False)):
            self.assertEqual(release.asset_is_linux_riscv64(name), ok, name)

    def test_a_failed_read_changes_nothing(self):
        rec = released_wait(distributions=[])
        out = tick(rec, github=collect.CollectError("GET releases: HTTP 502"))
        self.assertEqual(kinds(out), [])
        self.assertEqual(staged(out, "contributions"), [])

    def test_a_named_pypi_contract_never_reads_github(self):
        rec = released_wait(contract="contract-1", distributions=[])
        out = tick(rec, github=AssertionError("GitHub read"), contracts=[TestRelease.CONTRACT],
                   pypi=TestRelease().pypi("proj-1.1.0-cp312-cp312-manylinux_2_39_riscv64.whl"),
                   contains={"1.1.0": True})
        self.assertEqual(kinds(out), ["verify_release"])


class TestPypiWithoutContract(unittest.TestCase):
    """The ciso8601 shape: a PyPI project (`distributions`) and no target
    contract. Each distribution needs a non-yanked linux riscv64 wheel in the
    oldest release after the merge whose tag contains it."""

    def pypi(self, *releases, name="proj"):
        """``releases``: ``(version, uploaded, [(filename, yanked)])``."""
        return {name: {"releases": {v: [
            {"filename": f, "yanked": y, "digests": {"sha256": "0" * 64},
             "upload_time_iso_8601": up} for f, y in files] for v, up, files in releases}}}

    def wait(self, **kwargs):
        rec = released_wait(distributions=["proj"])
        return rec, tick(rec, **kwargs)

    def test_a_riscv64_wheel_of_a_release_that_contains_the_merge_verifies(self):
        for wheel in ("proj-1.1.0-cp312-cp312-manylinux_2_39_riscv64.whl",
                      "proj-1.1.0-cp312-cp312-musllinux_1_2_riscv64.whl",
                      "proj-1.1.0-py3-none-linux_riscv64.whl"):
            rec, out = self.wait(pypi=self.pypi(("1.1.0", "2026-11-22T00:00:00Z", [(wheel, False)])),
                                 contains={"1.1.0": True})
            self.assertEqual(kinds(out), ["verify_release"], wheel)
            after = final(out, rec)
            self.assertEqual(engine.state_key(after), "released.idle")
            [ev] = [e for e in staged(out, "evidence") if e["kind"] == "release_acceptance"]
            self.assertEqual(ev["data"]["releases"], {"proj": "1.1.0"})
            self.assertEqual(ev["data"]["wheels"], {"proj": [wheel]})

    def test_a_release_without_such_a_wheel_is_incomplete(self):
        for files in ([("proj-1.1.0-cp312-cp312-manylinux_2_39_x86_64.whl", False)],
                      [("proj-1.1.0-cp312-cp312-manylinux_2_39_riscv64.whl", True)],
                      [("proj-1.1.0.tar.gz", False)],
                      [("proj-1.1.0-py3-none-any.whl", False)],
                      [("proj-1.1.0-cp312-cp312-macosx_11_0_riscv64.whl", False)]):
            rec, out = self.wait(pypi=self.pypi(("1.1.0", "2026-11-22T00:00:00Z", files)),
                                 contains={"1.1.0": True})
            self.assertEqual(kinds(out), ["record_release_incomplete"], files)
            self.assertEqual(engine.state_key(final(out, rec)), "release_wait.idle")

    def test_it_never_reads_github_and_does_not_wait_for_a_human(self):
        rec, out = self.wait(github=AssertionError("GitHub read"), pypi=self.pypi())
        self.assertEqual(kinds(out), ["record_release_incomplete"])
        self.assertIn("no official release", staged(out, "events")[0]["details"]["incomplete"])

    def test_a_release_without_a_wheel_does_not_block_a_newer_one(self):
        pypi = self.pypi(
            ("1.1.0", "2026-11-22T00:00:00Z", [("proj-1.1.0-py3-none-any.whl", False)]),
            ("1.2.0", "2026-11-23T00:00:00Z",
             [("proj-1.2.0-cp312-cp312-manylinux_2_39_riscv64.whl", False)]))
        rec, out = self.wait(pypi=pypi, contains={"1.1.0": True, "1.2.0": True})
        self.assertEqual(kinds(out), ["verify_release"])
        self.assertEqual(final(out, rec)["release_acceptance"]["complete"], True)

    def test_a_release_before_the_merge_or_without_it_is_not_a_candidate(self):
        wheel = "proj-1.1.0-cp312-cp312-manylinux_2_39_riscv64.whl"
        for upload, contains in (("2026-11-19T00:00:00Z", True), ("2026-11-22T00:00:00Z", False)):
            rec, out = self.wait(pypi=self.pypi(("1.1.0", upload, [(wheel, False)])),
                                 contains={"1.1.0": contains})
            self.assertEqual(kinds(out), ["record_release_incomplete"])

    def test_a_distribution_missing_from_pypi_needs_an_operator(self):
        rec, out = self.wait(pypi={})
        self.assertEqual(final(out, rec)["pending_human_action"]["kind"],
                         release.DISTRIBUTION_MISSING)

    def test_every_distribution_needs_a_wheel(self):
        rec = released_wait(distributions=["a", "b"])
        wheel = "{n}-1.0-cp312-cp312-manylinux_2_39_riscv64.whl"
        pypi = {**self.pypi(("1.0", "2026-11-22T00:00:00Z", [(wheel.format(n="a"), False)]), name="a"),
                **self.pypi(("1.0", "2026-11-22T00:00:00Z", [("b-1.0-py3-none-any.whl", False)]),
                            name="b")}
        out = tick(rec, pypi=pypi, contains={"1.0": True})
        self.assertEqual(kinds(out), ["record_release_incomplete"])
        self.assertIn("b:", staged(out, "events")[0]["details"]["incomplete"])

    def test_a_named_contract_keeps_its_rows_whatever_the_distributions(self):
        rec = released_wait(contract="contract-1", distributions=["other"])
        pypi = TestRelease().pypi("proj-1.1.0-cp312-cp312-manylinux_2_39_x86_64.whl")
        out = tick(rec, contracts=[TestRelease.CONTRACT], pypi=pypi, contains={"1.1.0": True})
        self.assertEqual(kinds(out), ["record_release_incomplete"])


class TestLedgerAndResponses(unittest.TestCase):
    def test_upstream_messages_and_quoted_comments(self):
        rec = record()
        out = tick(rec, feedback=INQUIRY, verdict="passed")
        [event] = staged(out, "events")
        event["sequence"] = 3
        body = status_ledger.render(event, final(out, rec), "https://github.com/run")
        self.assertIn("on the upstream PR", body)
        self.assertIn("> Why riscv64 [`@maintainer`](https://github.com/maintainer)?", body)
        for verb, kwargs in (("record_merge", dict(pr=pull(merged=True, state="closed"))),
                             ("record_pr_closed_unmerged", dict(pr=pull(state="closed"))),
                             ("record_upstream_ci_failure", dict(verdict="failed")),
                             ("record_head_change", dict(pr=pull(head=SHA_B), branch=SHA_B))):
            with self.subTest(verb=verb):
                out = tick(rec, **kwargs)
                [event] = [e for e in staged(out, "events") if e["kind"] == verb]
                event["sequence"] = 3
                text = status_ledger.render(event, final(out, rec), "https://github.com/run")
                self.assertNotIn(verb.replace("_", " ").capitalize(), text)

    def test_nothing_is_answered_on_the_upstream_pr(self):
        rec = record()
        self.assertEqual(review_response.apply(object(), record=rec, task={}, proposal={},
                                               outcome={"status": "published",
                                                        "candidate": SHA_B}), [])


if __name__ == "__main__":
    unittest.main()
