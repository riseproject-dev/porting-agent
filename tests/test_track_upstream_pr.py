# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""`/upstreaming track`: the upstream PR to follow, named by command.

The command records the pull request it names as the upstream PR of the
contribution, in place of the recorded one if any. It applies in upstream
review, where a pull request is tracked already, and after a park, and
nowhere else. The pull
request is read by the collector and must be one of the upstream repository,
open or merged.

The pipeline writes one branch, `riscv64` of the contribution fork. A pull
request from that branch returns to the usual upstream review
(``track_fork_pr``), when the record holds what that review works with. Any other is tracked for accounting only
(``track_upstream_pr``, the phase ``upstream_tracking``): the pipeline reads
its state, a merge leads to the release wait, a closure without a merge to a
human wait, and nothing is ever written to it.
"""

from __future__ import annotations

import contextlib
import copy
import io
import unittest
from datetime import datetime
from unittest import mock

from pipeline import (
    collect,
    command_feedback,
    commands,
    engine,
    issue_status,
    schemas,
    status_ledger,
)
from pipeline import lifecycle as lc
from pipeline import tick as tick_module
from pipeline.steps import decide
from tests import helpers
from tests.helpers import NOW, OWNER, SHA_A, SHA_B, apply_command, contribution, policy
from tests.test_command_grammar import admitted_states, record_in
from tests.test_late_results import ci_snapshot

T = datetime.fromisoformat("2026-11-23T09:00:00+00:00")
POLICY = policy()
URL = "https://github.com/example/proj/pull/123"
# What the collector read for the pull request a command names: one a
# maintainer opened from a branch of the upstream repository itself.
TRACKED = {"id": 123000, "number": 123, "url": URL, "state": "open", "merged": False,
           "merged_at": None, "base_ref": "main", "base_repository_id": 1,
           "head_ref": "maintainer-riscv64", "head_sha": SHA_B, "head_repository_id": 1,
           "author": "maintainer"}
PENDING = {"kind": "pr_closed_unmerged", "requested_at": NOW, "reminded_at": None,
           "escalated_at": None, "counter": None}


def track(revision: int | None = None, pr: str = "123") -> commands.Command:
    named = "" if revision is None else f" revision={revision}"
    return commands.parse(f'/upstreaming track{named} pr={pr} reason="merged another way"')


def tracking(activity: str = "idle", **fields) -> dict:
    """A record that tracks pull request 123."""
    pr = {"id": 123000, "number": 123, "url": URL, "head_repository_id": 1,
          "head_ref": "maintainer-riscv64", "head_sha": SHA_B, "base_ref": "main",
          "registered_by": OWNER}
    rec = contribution(phase="upstream_tracking", activity=activity, upstream_pr=pr,
                       scope_coverage_complete=True, **fields)
    if activity == "waiting_human":
        rec["pending_human_action"] = dict(PENDING)
    schemas.validate("contribution", rec)
    return rec


def observed(state="open", merged=False):
    """The tracked pull request as ``collect.upstream_pull`` reads it."""
    return {"id": 123000, "number": 123, "state": state, "merged": merged,
            "merged_at": "2026-11-23T08:00:00Z" if merged else None,
            "merge_commit_sha": "e" * 40 if merged else None, "base_ref": "main",
            "base_repository_id": 1, "head_ref": "maintainer-riscv64", "head_sha": SHA_B,
            "head_repository_id": 1}


# The pull request of the contribution fork, as the collector reads it for a
# command: from `riscv64` of the fork (repository 2), against `main`.
FORK_PULL = dict(TRACKED, id=125000, number=125, url=URL.replace("123", "125"),
                 head_ref="riscv64", head_repository_id=2, author="owner")
TRACK_STATES = {"upstream_review.waiting_ci_or_review", "upstream_review.fix_needed",
                "upstream_review.agent_running", "upstream_review.waiting_human",
                lc.TRACKING, lc.TRACKING_WAIT, "parked.idle"}


def reviewing(activity: str = "waiting_human", **fields) -> dict:
    """A record in upstream review of pull request 9, from `riscv64` of its
    fork; in the wait, that pull request was closed without a merge."""
    rec = record_in(f"upstream_review.{activity}")
    if activity == "waiting_human":
        rec["pending_human_action"] = dict(PENDING)
    rec.update(fields)
    schemas.validate("contribution", rec)
    return rec


def tick(rec, *, pr=None, comments=(), tracked_pulls=None):
    """One tick of ``rec`` whose observation reads ``pr`` (an exception is
    raised by the read), on a fork whose `riscv64` is at the head ``pr``
    names and whose CI is still running."""
    snapshot = tick_module.Snapshot({"c": copy.deepcopy(rec)}, {}, {}, {})

    def upstream_pull(_api, _record):
        if isinstance(pr, BaseException):
            raise pr
        return copy.deepcopy(pr or observed())

    head = pr["head_sha"] if isinstance(pr, dict) else SHA_B
    branch = {"head": head, "tree": "t" * 40, "parents": [SHA_A]}
    with mock.patch("pipeline.observe_ci.collect.upstream_pull", side_effect=upstream_pull), \
            mock.patch("pipeline.observe_ci.collect.branch_head", return_value=branch), \
            mock.patch("pipeline.observe_ci.collect.upstream_review_feedback",
                       return_value=None), \
            mock.patch("pipeline.observe_ci.collect.development_review_feedback",
                       return_value=None), \
            mock.patch("pipeline.observe_ci.collect.ci_snapshot",
                       return_value=ci_snapshot(head, "pending")), \
            contextlib.redirect_stderr(io.StringIO()), helpers.no_allocation():
        return tick_module.tick(helpers.NoReadApi(), snapshot, policy=POLICY, now=T,
                                publications=[], comments=list(comments), observe=True,
                                task_runs=[], tracked_pulls=tracked_pulls or {})


def final(out, rec):
    staged = [r for kind, r in out.staged if kind == "contributions"]
    return staged[-1] if staged else rec


def kinds(out):
    return [e["kind"] for kind, e in out.staged if kind == "events"]


class TestGrammar(unittest.TestCase):
    def test_the_pull_request_is_a_number_or_a_url(self):
        for text, expected in (
                ("/upstreaming track pr=123", (None, 123)),
                ("/upstreaming track pr=#123", (None, 123)),
                (f"/upstreaming track pr={URL}", ("example/proj", 123)),
                (f"/upstreaming track revision=4 pr={URL}/ reason=r", ("example/proj", 123))):
            with self.subTest(text=text):
                self.assertEqual(commands.tracked_pull(commands.parse(text)), expected)
        self.assertNotIn("revision", commands.parse("/upstreaming track pr=1").args)

    def test_anything_else_is_not_a_command(self):
        for text in ("/upstreaming track",
                     "/upstreaming track revision=3",
                     "/upstreaming track pr=abc",
                     "/upstreaming track pr=https://gitlab.com/example/proj/pull/1",
                     "/upstreaming track pr=https://github.com/example/proj/issues/1",
                     f"/upstreaming track pr={URL}/files",
                     f"/upstreaming track pr=123 head={SHA_A}"):
            with self.subTest(text=text), self.assertRaises(commands.CommandError):
                commands.parse(text)

    def test_a_rejected_track_is_answered_with_its_form(self):
        self.assertEqual(command_feedback.TEMPLATES["track"], commands.TRACK_FORM)
        self.assertIn("pr=", commands.TRACK_FORM)


class TestTheCommandOnTheTable(unittest.TestCase):
    def test_it_applies_in_upstream_review_where_a_pull_request_is_tracked_and_parked(self):
        self.assertEqual(set(engine.command_states("track")), TRACK_STATES)
        for verb in decide.TRACK_VERBS:
            self.assertEqual(set(lc.rule_states(verb)), TRACK_STATES)
        self.assertEqual(collect.TRACK_PHASES, {"upstream_review", "upstream_tracking", "parked"})
        for state, rec in admitted_states():
            for pull in (TRACKED, FORK_PULL):
                with self.subTest(state=state, pull=pull["number"]):
                    out = apply_command(rec, track(), tracked_pull=dict(pull))
                    self.assertEqual(out.accepted, state in TRACK_STATES, out.reason)
                    if not out.accepted:
                        self.assertEqual(out.record, rec)
                        self.assertIn("it applies in `parked.idle`, `upstream_review.",
                                      out.reason)

    def test_a_pull_request_the_pipeline_cannot_write_is_tracked_for_accounting(self):
        for state in sorted(TRACK_STATES):
            rec = record_in(state)
            with self.subTest(state=state):
                out = apply_command(rec, track(), tracked_pull=dict(TRACKED))
                self.assertTrue(out.accepted, out.reason)
                after = out.record
                self.assertEqual((out.verb, engine.state_key(after)),
                                 ("track_upstream_pr", lc.TRACKING))
                self.assertEqual((after["upstream_pr"]["number"], after["upstream_pr"]["id"]),
                                 (123, 123000))
                self.assertEqual(after["upstream_pr"]["registered_by"], OWNER)
                # Nothing of the work is discarded, and no new generation or
                # revision starts.
                for field in ("revision", "generation", "fork", "plan_evidence_id",
                              "scope_paths", "pending_feedback_evidence_ids"):
                    self.assertEqual(after[field], rec[field], field)
                for field in ("active_task", "pending_human_action", "parked_reason",
                              "previous_phase"):
                    self.assertIsNone(after[field], field)
                self.assertEqual(lc.requirement_problems(lc.TRACKING, after), [])
                schemas.validate("contribution", after)

    def test_the_pull_request_of_the_fork_returns_to_upstream_review(self):
        self.assertTrue(decide.tracked_pull_on_fork(record_in(lc.TRACKING), FORK_PULL))
        for state in sorted(TRACK_STATES):
            rec = record_in(state)
            rec.update(last_ci_evidence_id="ci-1-9-1", pending_feedback_evidence_ids=["review-1"])
            with self.subTest(state=state):
                out = apply_command(rec, track(pr="125"), tracked_pull=dict(FORK_PULL))
                self.assertTrue(out.accepted, out.reason)
                after = out.record
                self.assertEqual((out.verb, engine.state_key(after)),
                                 ("track_fork_pr", "upstream_review.waiting_ci_or_review"))
                self.assertEqual(after["upstream_pr"], {
                    "id": 125000, "number": 125, "url": URL.replace("123", "125"),
                    "head_repository_id": 2, "head_ref": "riscv64", "head_sha": SHA_B,
                    "base_ref": "main", "registered_by": OWNER})
                # The work that was requested is no longer: the task is
                # cleared under a new revision, and CI is read again.
                self.assertEqual(after["revision"], rec["revision"] + 1)
                for field in ("active_task", "pending_human_action", "last_ci_evidence_id",
                              "parked_reason", "previous_phase"):
                    self.assertIsNone(after[field], field)
                for field in ("generation", "fork", "plan_evidence_id", "scope_paths",
                              "pending_feedback_evidence_ids"):
                    self.assertEqual(after[field], rec[field], field)
                self.assertEqual(lc.requirement_problems(engine.state_key(after), after), [])
                self.assertEqual(engine.evidence_head(after), SHA_B)
                schemas.validate("contribution", after)

    def test_only_riscv64_of_the_fork_against_the_base_is_worked_on(self):
        rec = record_in(lc.TRACKING)
        cases = {"another branch of the fork": dict(FORK_PULL, head_ref="riscv64-dev"),
                 "riscv64 of another fork": dict(FORK_PULL, head_repository_id=77),
                 "a branch of the upstream": dict(FORK_PULL, head_repository_id=1),
                 "a fork that is gone": dict(FORK_PULL, head_repository_id=0),
                 "another base branch": dict(FORK_PULL, base_ref="release-1")}
        for name, pull in cases.items():
            with self.subTest(case=name):
                self.assertFalse(decide.tracked_pull_on_fork(rec, pull))
                out = apply_command(rec, track(pr="125"), tracked_pull=pull)
                self.assertTrue(out.accepted, out.reason)
                self.assertEqual((out.verb, engine.state_key(out.record)),
                                 ("track_upstream_pr", lc.TRACKING))

    def test_a_request_parked_by_planning_tracks_the_upstream_work(self):
        # Planning parked the request because the upstream already works on
        # the port: no plan admits development, and nothing was submitted.
        parked = contribution(phase="parked", activity="idle", plan_evidence_id="plan-1",
                              scope_paths=[], parked_reason="upstream work in progress",
                              previous_phase="planning")
        schemas.validate("contribution", parked)
        out = apply_command(parked, track(), tracked_pull=dict(TRACKED))
        self.assertTrue(out.accepted, out.reason)
        after = out.record
        self.assertEqual((out.verb, engine.state_key(after), after["upstream_pr"]["number"]),
                         ("track_upstream_pr", lc.TRACKING, 123))
        self.assertEqual((after["generation"], after["revision"]),
                         (parked["generation"], parked["revision"]))
        self.assertIsNone(after["parked_reason"])
        schemas.validate("contribution", after)
        # Without a plan the pipeline cannot work on a pull request, even one
        # from `riscv64` of its fork: it is tracked for accounting only.
        self.assertFalse(decide.tracked_pull_on_fork(parked, FORK_PULL))
        out = apply_command(parked, track(pr="125"), tracked_pull=dict(FORK_PULL))
        self.assertEqual((out.verb, engine.state_key(out.record)),
                         ("track_upstream_pr", lc.TRACKING))
        # A request parked before its fork exists tracks too.
        unforked = dict(parked, fork=None)
        out = apply_command(unforked, track(), tracked_pull=dict(TRACKED))
        self.assertTrue(out.accepted, out.reason)
        self.assertEqual(lc.requirement_problems(lc.TRACKING, out.record), [])

    def test_a_tracked_pull_request_holds_back_no_restart(self):
        # A park after tracking keeps the tracked pull request in the record.
        # The pipeline does not write it, so it refuses no refresh, where an
        # open pull request from `riscv64` of the fork does.
        tracked = apply_command(tracking(), commands.parse('/upstreaming park reason="x"')).record
        refresh = commands.parse(f'/upstreaming refresh revision={tracked["revision"]} reason=r')
        out = apply_command(tracked, refresh, upstream_pr={"state": "open"})
        self.assertTrue(out.accepted, out.reason)
        self.assertEqual(engine.state_key(out.record), "queued.idle")
        self.assertIsNone(out.record["upstream_pr"])
        own = record_in("parked.idle")
        own["upstream_pr"] = reviewing()["upstream_pr"]
        refresh = commands.parse(f'/upstreaming refresh revision={own["revision"]} reason=r')
        self.assertFalse(apply_command(own, refresh, upstream_pr={"state": "open"}).accepted)

    def test_it_replaces_the_recorded_pull_request(self):
        closed = reviewing()
        out = apply_command(closed, track(), tracked_pull=dict(TRACKED, state="closed",
                                                                merged=True))
        self.assertTrue(out.accepted, out.reason)
        self.assertEqual(out.verb, "track_upstream_pr")
        self.assertEqual(out.record["upstream_pr"], {
            "id": 123000, "number": 123, "url": URL, "head_repository_id": 1,
            "head_ref": "maintainer-riscv64", "head_sha": SHA_B, "base_ref": "main",
            "registered_by": OWNER})
        details = out.event["details"]
        self.assertEqual((details["pr_number"], details["replaces_pr_number"], details["url"],
                          details["pr_state"], details["author"]),
                         (123, 9, URL, "merged", "maintainer"))
        # Tracking again replaces it once more, and the pull request of the
        # fork returns to upstream review.
        again = apply_command(out.record, track(pr="124"), tracked_pull=dict(
            TRACKED, id=124000, number=124, url=URL.replace("123", "124")))
        self.assertTrue(again.accepted, again.reason)
        self.assertEqual((engine.state_key(again.record), again.record["upstream_pr"]["number"]),
                         (lc.TRACKING, 124))
        back = apply_command(again.record, track(pr="125"), tracked_pull=dict(FORK_PULL))
        self.assertEqual((back.verb, engine.state_key(back.record),
                          back.event["details"]["replaces_pr_number"]),
                         ("track_fork_pr", "upstream_review.waiting_ci_or_review", 124))

    def test_a_revision_is_optional_and_a_stale_one_is_taken(self):
        rec = record_in("upstream_review.waiting_ci_or_review", revision=7)
        for revision in (None, 7, 2):
            with self.subTest(revision=revision):
                out = apply_command(rec, track(revision), tracked_pull=dict(TRACKED))
                self.assertTrue(out.accepted, out.reason)
                self.assertEqual(out.record["revision"], 7)
                out = apply_command(rec, track(revision, pr="125"),
                                    tracked_pull=dict(FORK_PULL))
                self.assertTrue(out.accepted, out.reason)
                self.assertEqual(out.record["revision"], 8)

    def test_it_is_taken_while_paused_and_keeps_the_pause(self):
        self.assertIn("/upstreaming track", engine.PAUSED_COMMANDS)
        rec = record_in("upstream_review.waiting_ci_or_review")
        rec.update(paused=True, paused_at=NOW, paused_by="human", paused_reason="hold")
        for pull, state in ((TRACKED, lc.TRACKING),
                            (FORK_PULL, "upstream_review.waiting_ci_or_review")):
            with self.subTest(pull=pull["number"]):
                out = apply_command(rec, track(), tracked_pull=dict(pull))
                self.assertTrue(out.accepted, out.reason)
                self.assertEqual(engine.state_key(out.record), state)
                for field in ("paused", "paused_at", "paused_by", "paused_reason"):
                    self.assertEqual(out.record[field], rec[field], field)

    def test_a_pull_request_that_cannot_be_tracked_is_refused_with_its_reason(self):
        rec = reviewing()
        cases = {
            "not read": (None, "was not read in this tick"),
            "unreadable": ({"error": "`example/proj` has no pull request #123"},
                           "has no pull request #123"),
            "another repository": (dict(TRACKED, base_repository_id=77),
                                   "not against the recorded upstream repository"),
            "closed without a merge": (dict(TRACKED, state="closed"),
                                       "closed without a merge"),
            "of the fork, closed without a merge": (dict(FORK_PULL, state="closed"),
                                                    "closed without a merge"),
        }
        for name, (pull, why) in cases.items():
            with self.subTest(case=name):
                out = apply_command(rec, track(), tracked_pull=pull)
                self.assertFalse(out.accepted)
                self.assertIn(why, out.reason)
                self.assertEqual(out.record, rec)
                self.assertIsNotNone(decide.tracked_pull_problem(rec, pull))
        self.assertIsNone(decide.tracked_pull_problem(rec, dict(TRACKED)))
        self.assertIsNone(decide.tracked_pull_problem(
            rec, dict(TRACKED, state="closed", merged=True)))

    def test_the_head_of_a_tracked_pull_request_may_be_gone(self):
        # The fork a merged pull request came from may be deleted.
        out = apply_command(reviewing(), track(),
                            tracked_pull=dict(TRACKED, state="closed", merged=True,
                                              head_repository_id=0))
        self.assertTrue(out.accepted, out.reason)
        self.assertEqual(out.record["upstream_pr"]["head_repository_id"], 0)
        schemas.validate("contribution", out.record)

    def test_the_tracked_states_are_left_by_their_rows_only(self):
        exits = {(e.verb, e.target) for e in lc.state_edges(lc.TRACKING) if e.target != e.source}
        self.assertEqual(exits, {("record_merge", "release_wait.idle"),
                                 ("record_pr_closed_unmerged", lc.TRACKING_WAIT),
                                 ("track_fork_pr", "upstream_review.waiting_ci_or_review"),
                                 ("park_contribution", "parked.idle"),
                                 ("abandon", "closed.idle"),
                                 ("withdraw_deleted_issue", "closed.idle")})
        exits = {(e.verb, e.target) for e in lc.state_edges(lc.TRACKING_WAIT)
                 if e.target != e.source}
        self.assertEqual(exits, {("record_merge", "release_wait.idle"),
                                 ("resume_tracking", lc.TRACKING),
                                 ("track_upstream_pr", lc.TRACKING),
                                 ("track_fork_pr", "upstream_review.waiting_ci_or_review"),
                                 ("park_contribution", "parked.idle"),
                                 ("abandon", "closed.idle"),
                                 ("withdraw_deleted_issue", "closed.idle")})
        # No task is ever requested for a pull request tracked for accounting.
        for state in (lc.TRACKING, lc.TRACKING_WAIT):
            self.assertFalse(lc.LIFECYCLE[state].launches)
            for edge in lc.state_edges(state):
                self.assertNotIn(edge.transition.effects.task, ("allocate", "reallocate"))

    def test_a_resume_needs_the_pull_request_open_again(self):
        waiting = tracking("waiting_human")
        resume = commands.parse(f'/upstreaming resume revision={waiting["revision"]} reason=r')
        self.assertFalse(apply_command(waiting, resume).accepted)
        self.assertFalse(apply_command(waiting, resume, upstream_pr={"state": "closed"}).accepted)
        out = apply_command(waiting, resume, upstream_pr={"state": "open"})
        self.assertTrue(out.accepted, out.reason)
        self.assertEqual((out.verb, engine.state_key(out.record)),
                         ("resume_tracking", lc.TRACKING))
        self.assertIsNone(out.record["pending_human_action"])
        self.assertEqual(out.record["revision"], waiting["revision"] + 1)

    def test_park_and_abandon_apply_to_a_tracked_contribution(self):
        for state in ("idle", "waiting_human"):
            rec = tracking(state)
            parked = apply_command(rec, commands.parse('/upstreaming park reason="x"'))
            self.assertTrue(parked.accepted, parked.reason)
            self.assertEqual((engine.state_key(parked.record), parked.record["previous_phase"]),
                             ("parked.idle", "upstream_tracking"))
            schemas.validate("contribution", parked.record)
            closed = apply_command(rec, commands.parse('/upstreaming abandon reason="x"'))
            self.assertEqual(engine.state_key(closed.record), "closed.idle")


class TestObservation(unittest.TestCase):
    """A tracked pull request is read for its state only."""

    def test_idle_takes_the_row_of_what_the_pull_request_became(self):
        cases = {"open": (observed(), [], lc.TRACKING),
                 "merged": (observed("closed", merged=True), ["record_merge"],
                            "release_wait.idle"),
                 "closed": (observed("closed"), ["record_pr_closed_unmerged"], lc.TRACKING_WAIT)}
        for name, (pr, verbs, state) in cases.items():
            with self.subTest(case=name):
                rec = tracking()
                out = tick(rec, pr=pr)
                self.assertEqual(out.failures, [])
                self.assertEqual(kinds(out), verbs)
                after = final(out, rec)
                self.assertEqual(engine.state_key(after), state)
                schemas.validate("contribution", after)
        merged = final(tick(tracking(), pr=observed("closed", merged=True)), None)
        self.assertEqual((merged["merge"]["merge_sha"], merged["merge"]["target_ref"]),
                         ("e" * 40, "main"))
        closed = final(tick(tracking(), pr=observed("closed")), None)
        self.assertEqual(closed["pending_human_action"]["kind"], "pr_closed_unmerged")

    def test_the_wait_records_a_merge_and_nothing_else(self):
        rec = tracking("waiting_human")
        for pr in (observed("closed"), observed()):
            out = tick(rec, pr=pr)
            self.assertEqual((out.failures, kinds(out)), ([], []))
        out = tick(rec, pr=observed("closed", merged=True))
        self.assertEqual(kinds(out), ["record_merge"])
        after = final(out, rec)
        self.assertEqual(engine.state_key(after), "release_wait.idle")
        self.assertIsNone(after["pending_human_action"])

    def test_a_failed_read_decides_nothing_and_holds_back_no_command(self):
        rec = tracking()
        body = '/upstreaming park reason="x"'
        out = tick(rec, pr=collect.CollectError("HTTP 502"), comments=[
            {"issue_number": 12, "comment": {"id": 900, "body": body, "user": dict(OWNER)}}])
        self.assertEqual(out.failures, [])
        self.assertEqual(kinds(out), ["park_contribution"])
        entry = next(e for e in out.report["observation"]
                     if e.get("contribution") == rec["contribution_id"])
        self.assertIn("HTTP 502", entry["upstream_pr_unavailable"])

    def test_nothing_of_the_fork_is_read(self):
        # The observation of a tracked pull request reads that pull request
        # only: `NoReadApi` refuses every other read.
        out = tick(tracking(), pr=observed())
        self.assertEqual(out.failures, [])
        entry = next(e for e in out.report["observation"]
                     if e.get("contribution") == "example--proj/12")
        self.assertEqual(entry["upstream_pr"], {"number": 123, "state": "open", "merged": False,
                                                "head": SHA_B})
        self.assertNotIn("fork", entry)


class TestThroughTheTick(unittest.TestCase):
    """The pull request of the fork was closed, and the change went upstream
    another way."""

    def comment(self, body, cid=900):
        return {"issue_number": 12, "comment": {"id": cid, "body": body, "user": dict(OWNER)}}

    def closed(self):
        """The pull request 9 of the record, read closed without a merge."""
        return dict(observed("closed"), id=9, number=9, head_ref="riscv64", head_sha=SHA_A,
                    head_repository_id=2)

    def test_a_pull_request_the_maintainer_merged_leads_to_the_release_wait(self):
        rec = reviewing()
        posted = self.comment(f"/upstreaming track pr={URL}")
        key = collect.tracked_pull_key(12, commands.parse(posted["comment"]["body"]))
        merged = dict(TRACKED, state="closed", merged=True, merged_at="2026-11-23T08:00:00Z")
        out = tick(rec, pr=self.closed(), comments=[posted], tracked_pulls={key: merged})
        self.assertEqual(out.failures, [])
        self.assertEqual(kinds(out), ["track_upstream_pr"])
        [receipt] = [r for k, r in out.staged if k == "commands"]
        self.assertEqual(receipt["result"], "accepted")
        after = final(out, rec)
        self.assertEqual((engine.state_key(after), after["upstream_pr"]["number"]),
                         (lc.TRACKING, 123))
        # The next tick reads the tracked pull request and records its merge.
        out = tick(after, pr=observed("closed", merged=True))
        self.assertEqual(kinds(out), ["record_merge"])
        self.assertEqual(engine.state_key(final(out, after)), "release_wait.idle")

    def test_a_new_pull_request_from_the_fork_is_reviewed_as_usual(self):
        rec = reviewing()
        posted = self.comment("/upstreaming track pr=125")
        out = tick(rec, pr=self.closed(), comments=[posted],
                   tracked_pulls={"12:125": dict(FORK_PULL)})
        self.assertEqual((out.failures, kinds(out)), ([], ["track_fork_pr"]))
        after = final(out, rec)
        self.assertEqual((engine.state_key(after), after["upstream_pr"]["number"],
                          after["revision"]),
                         ("upstream_review.waiting_ci_or_review", 125, rec["revision"] + 1))
        # The next tick observes it as upstream review observes its pull
        # request: open, at the recorded head, CI running.
        opened = dict(observed(), id=125000, number=125, head_ref="riscv64",
                      head_repository_id=2)
        out = tick(after, pr=opened)
        self.assertEqual((out.failures, kinds(out)), ([], []))
        # A head the pipeline did not publish is recorded, as for every
        # pull request it works on.
        out = tick(after, pr=dict(opened, head_sha=SHA_A))
        self.assertEqual(kinds(out), ["record_head_change"])

    def test_a_tracked_contribution_returns_to_upstream_review(self):
        rec = tracking()
        out = tick(rec, pr=observed(), comments=[self.comment("/upstreaming track pr=125")],
                   tracked_pulls={"12:125": dict(FORK_PULL)})
        self.assertEqual((out.failures, kinds(out)), ([], ["track_fork_pr"]))
        self.assertEqual(engine.state_key(final(out, rec)),
                         "upstream_review.waiting_ci_or_review")

    def test_a_command_whose_pull_request_was_not_read_is_rejected(self):
        rec = reviewing()
        for pulls, why in (({}, "was not read"),
                           ({"12:55": {"error": "`example/proj` has no pull request #55"}},
                            "has no pull request #55")):
            with self.subTest(why=why):
                out = tick(rec, pr=self.closed(),
                           comments=[self.comment("/upstreaming track pr=55")],
                           tracked_pulls=pulls)
                self.assertEqual((out.failures, kinds(out)), ([], []))
                [receipt] = [r for k, r in out.staged if k == "commands"]
                self.assertEqual(receipt["result"], "rejected")
                self.assertIn(why, receipt["reason"])

    def test_a_contribution_parked_after_a_closed_pull_request_tracks_the_merged_one(self):
        # Issue 28: the pull request of the fork was closed, the contribution
        # was parked, and the maintainer merged a pull request of their own.
        rec = record_in("parked.idle")
        rec.update(upstream_pr=reviewing()["upstream_pr"], previous_phase="upstream_review",
                   parked_reason=f"merged with {URL}", pending_human_action=dict(PENDING))
        schemas.validate("contribution", rec)
        merged = dict(TRACKED, state="closed", merged=True, merged_at="2026-11-23T08:00:00Z")
        out = tick(rec, pr=self.closed(), comments=[self.comment(f"/upstreaming track pr={URL}")],
                   tracked_pulls={f"12:{URL}": merged})
        self.assertEqual((out.failures, kinds(out)), ([], ["track_upstream_pr"]))
        after = final(out, rec)
        self.assertEqual((engine.state_key(after), after["upstream_pr"]["number"]),
                         (lc.TRACKING, 123))
        out = tick(after, pr=observed("closed", merged=True))
        self.assertEqual(kinds(out), ["record_merge"])
        self.assertEqual(engine.state_key(final(out, after)), "release_wait.idle")

    def test_a_parked_contribution_returns_to_review_of_a_new_pull_request_of_the_fork(self):
        rec = record_in("parked.idle")
        rec.update(upstream_pr=reviewing()["upstream_pr"], previous_phase="upstream_review")
        out = tick(rec, pr=self.closed(), comments=[self.comment("/upstreaming track pr=125")],
                   tracked_pulls={"12:125": dict(FORK_PULL)})
        self.assertEqual((out.failures, kinds(out)), ([], ["track_fork_pr"]))
        after = final(out, rec)
        self.assertEqual((engine.state_key(after), after["generation"], after["revision"]),
                         ("upstream_review.waiting_ci_or_review", rec["generation"],
                          rec["revision"] + 1))
        schemas.validate("contribution", after)

    def test_it_does_not_apply_before_upstream_review(self):
        rec = record_in("handoff.waiting_upstream_pr")
        out = apply_command(rec, track(), tracked_pull=dict(TRACKED))
        self.assertFalse(out.accepted)
        self.assertIn("does not apply in `handoff.waiting_upstream_pr`", out.reason)
        self.assertEqual(out.record, rec)


class FakeApi:
    """The upstream repository as the collector reads it."""

    def __init__(self, pulls):
        self.pulls, self.calls = pulls, []

    def get(self, path, **_kwargs):
        self.calls.append(path)
        number = int(path.rsplit("/", 1)[1])
        if not path.startswith("/repos/example/proj/pulls/") or number not in self.pulls:
            raise collect.CollectError(f"GET {path}: HTTP 404", status=404)
        if isinstance(self.pulls[number], BaseException):
            raise self.pulls[number]
        return copy.deepcopy(self.pulls[number])


def github_pull(number=123, state="open", merged_at=None, head_repo=1):
    return {"id": number * 1000, "number": number, "state": state, "merged": bool(merged_at),
            "merged_at": merged_at, "user": {"login": "maintainer"},
            "base": {"ref": "main", "repo": {"id": 1}},
            "head": {"ref": "maintainer-riscv64", "sha": SHA_B,
                     "repo": {"id": head_repo} if head_repo else None}}


class TestCollector(unittest.TestCase):
    def comment(self, body, cid, actor=OWNER, issue=12):
        return {"issue_number": issue, "comment": {"id": cid, "body": body, "user": dict(actor)}}

    def read(self, api, comments, consumed=(), rec=None):
        return collect.tracked_pulls(api, [rec or reviewing()], POLICY, comments, consumed)

    def test_each_posted_track_reads_its_pull_request(self):
        api = FakeApi({123: github_pull(), 124: github_pull(124, "closed", "2026-11-20T00:00:00Z",
                                                            head_repo=None)})
        out = self.read(api, [self.comment("/upstreaming track pr=123", 1),
                              self.comment(f"/upstreaming track pr={URL.replace('123', '124')}", 2),
                              self.comment('/upstreaming park reason="x"', 3)])
        self.assertEqual(api.calls, ["/repos/example/proj/pulls/123",
                                     "/repos/example/proj/pulls/124"])
        self.assertEqual(out["12:123"], dict(TRACKED))
        other = out[f"12:{URL.replace('123', '124')}"]
        self.assertEqual((other["number"], other["state"], other["merged"],
                          other["head_repository_id"]), (124, "closed", True, 0))
        self.assertIsNone(decide.tracked_pull_problem(reviewing(), other))

    def test_only_a_command_the_controller_can_take_is_read(self):
        stranger = {"id": 4242, "login": "stranger"}
        api = FakeApi({123: github_pull()})
        comments = [self.comment("/upstreaming track pr=123", 1, actor=stranger),
                    self.comment("/upstreaming track pr=123", 2),
                    self.comment("/upstreaming track pr=123", 3, issue=99),
                    self.comment("/upstreaming track", 4)]
        self.assertEqual(self.read(api, comments, consumed=[2]), {})
        # Nor is the pull request of a command posted where it does not apply.
        for state in ("closed.idle", "queued.idle", "development.waiting_ci",
                      "handoff.waiting_upstream_pr", "release_wait.idle"):
            self.assertEqual(self.read(api, [self.comment("/upstreaming track pr=123", 5)],
                                       rec=record_in(state)), {}, state)
        self.assertEqual(api.calls, [])
        for rec in (tracking(), record_in("parked.idle")):
            self.assertEqual(set(self.read(api, [self.comment("/upstreaming track pr=123", 5)],
                                           rec=rec)), {"12:123"})

    def test_errors_are_data(self):
        api = FakeApi({7: collect.CollectError("GET x: HTTP 502", status=502),
                       8: {"id": 8000, "number": 8, "title": "an issue"}})
        out = self.read(api, [
            self.comment("/upstreaming track pr=https://github.com/other/proj/pull/5", 1),
            self.comment("/upstreaming track pr=6", 2),
            self.comment("/upstreaming track pr=7", 3),
            self.comment("/upstreaming track pr=8", 4)])
        self.assertIn("not a pull request of the upstream repository",
                      out["12:https://github.com/other/proj/pull/5"]["error"])
        self.assertIn("has no pull request #6", out["12:6"]["error"])
        self.assertIn("could not be read", out["12:7"]["error"])
        self.assertIn("did not report a pull request", out["12:8"]["error"])
        # A pull request of another repository is refused unread.
        self.assertNotIn("/repos/other/proj/pulls/5", api.calls)


class TestWhatAHumanReads(unittest.TestCase):
    def test_the_entry_of_a_track_names_the_pull_request_and_what_follows(self):
        rec = reviewing()
        cases = ((TRACKED, lc.TRACKING, f"[upstream PR 123]({URL})",
                  ("now tracks", "not from its own `riscv64` branch", "never writes to it")),
                 (FORK_PULL, "upstream_review.waiting_ci_or_review",
                  f"[upstream PR 125]({URL.replace('123', '125')})",
                  ("now follows", "from its own `riscv64` branch", "answers them on `riscv64`")))
        for pull, state, link, texts in cases:
            with self.subTest(pull=pull["number"]):
                out = apply_command(rec, track(), tracked_pull=dict(pull))
                event = dict(out.event, sequence=31)
                self.assertTrue(status_ledger.notifies(event, engine.state_key(rec), state))
                body = status_ledger.render(event, out.record, "https://github.com/run")
                visible = body.partition("<details>")[0]
                self.assertIn(link, visible)
                for text in texts:
                    self.assertIn(text, visible)
                self.assertIn("**Your action:** Nothing to do.", visible)
                self.assertNotIn(chr(0x2014), body)

    def test_a_closed_pull_request_offers_to_track_another(self):
        for before in (tracking(), record_in("upstream_review.waiting_ci_or_review")):
            out = helpers.take(before, "record_pr_closed_unmerged", policy=POLICY, now=NOW,
                               cause_id="upstream-pr-9", facts={"upstream_pr_closed_unmerged"})
            self.assertTrue(out.accepted, out.reason)
            rec, state = out.record, engine.state_key(out.record)
            with self.subTest(state=state):
                event = dict(out.event, sequence=32)
                self.assertTrue(status_ledger.notifies(event, engine.state_key(before), state))
                visible = status_ledger.render(event, rec, "https://github.com/run") \
                    .partition("<details>")[0]
                self.assertIn("closed without a merge", visible)
                self.assertIn(f"/upstreaming track revision={rec['revision']} pr=NUMBER_OR_URL",
                              visible)
                self.assertIn(f"/upstreaming park revision={rec['revision']}", visible)
                self.assertEqual("/upstreaming resume" in visible, state == lc.TRACKING_WAIT)

    def test_the_status_of_a_tracked_contribution(self):
        self.assertEqual(issue_status.STATE_STATUS[lc.TRACKING], issue_status.IN_REVIEW)
        self.assertEqual(issue_status.BOARD_STATE_NAMES[lc.TRACKING_WAIT],
                         issue_status.BOARD_WAITING_HUMAN)


if __name__ == "__main__":
    unittest.main()
