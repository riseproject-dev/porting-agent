# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The remote effects the controller makes itself (``effects``), the fold of
their outcomes (``controller._fold_effect``, ``controller._effect_waits``),
and what the tick makes them with (``tick.remote_effects``).

Every effect is "read, then write if absent, then read back"; the row is
taken only on a matching read-back, a failed or unclear call takes no row
and is counted in `github_failures`, and the fork token of an effect is minted
once, just before its first write, for the one fork."""
from __future__ import annotations

import contextlib
import copy
import io
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from pipeline import (
    app_token,
    collect,
    dev_pr,
    effects,
    engine,
    handoff,
    lifecycle,
    provisioning,
    schemas,
    status_ledger,
    tokens,
)
from pipeline.common import CONTROL_REPO
from pipeline.steps import decide as controller
from scripts import ci_rerun
from tests.helpers import (
    NOW,
    OWNER,
    SHA_A,
    SHA_B,
    SHA_C,
    awaiting_submission,
    ci_record,
    contribution,
    holding_task,
    policy,
    remote_effects,
)

OPEN = policy(read_only=False)
T = datetime.fromisoformat(NOW)
FORK = "riseproject-upstreaming/proj"
LIMIT = lifecycle.budget_limit("github_failures", OPEN)
RUNS = [{"run_id": 5, "from_attempt": 1}]
APPROVAL = {"command_id": "comment-7", "actor": {"id": OWNER["id"], "login": OWNER["login"]},
            "head": SHA_A, "revision": 0, "evidence_ids": ["ci-2-7-1", "plan-1"]}


# --------------------------------------------------------------------------
# Records, one per effect


def unpublished(activity="fix_needed", **over):
    """A development record whose head has no development PR."""
    rec = contribution(activity=activity, **over)
    rec["fork"] = dict(rec["fork"], pr_number=None)
    if activity == "agent_running":
        rec, _identity = holding_task(rec, "development_patch")
    return rec


def silent(minutes=effects.CI_BOOTSTRAP_MINUTES, **over):
    """A record that waits for CI on its recorded PR and did not change for
    ``minutes``."""
    return contribution(updated_at=(T - timedelta(minutes=minutes)).isoformat(), **over)


def interrupted(**over):
    """A record that asks for a rerun of interrupted CI on its head."""
    return contribution(ci_rerun=ci_rerun.recorded(SHA_A, RUNS, "ci-2-5-1"), **over)


def building(**over):
    """A record in `handoff.preparing` at the step of the upstream branch."""
    return awaiting_submission(activity="preparing", pending_human_action=None,
                               handoff_approval=dict(APPROVAL),
                               submission_rewrite_id="rewrite-1", **over)


def preparing(**over):
    """A record in `handoff.preparing` at the step of the package: `riscv64`
    at ``SHA_B``, whose tests passed."""
    return awaiting_submission(activity="preparing", pending_human_action=None,
                               handoff_approval=dict(APPROVAL),
                               submission_rewrite_id="rewrite-1", clean_head_sha=SHA_B,
                               clean_head_ci_evidence_id="ci-2-8-1", **over)


def testing(**over):
    """A record in `handoff.preparing` at the step of the tests of the clean
    head ``SHA_B``."""
    return awaiting_submission(activity="preparing", pending_human_action=None,
                               handoff_approval=dict(APPROVAL),
                               submission_rewrite_id="rewrite-1", clean_head_sha=SHA_B, **over)


def counted(count):
    """``budget.github_failures`` with ``count`` failed calls counted."""
    return dict(lifecycle.fresh_github_failures(), count=count,
                since=NOW if count else None, at=NOW if count else None)


def spent(rec):
    return dict(rec, budget=dict(rec["budget"], github_failures=counted(LIMIT)))


def rewrite(collected_at=NOW):
    """The evidence of the accepted rewrite, as far as its expiry reads it,
    and the CI evidence the handoff records name."""
    return {"rewrite-1": {"evidence_id": "rewrite-1", "kind": "submission_rewrite",
                          "collected_at": collected_at, "data": {}},
            "ci-2-7-1": ci_record("ci-2-7-1", SHA_A)}


DUE = {
    effects.DEVELOPMENT_PR: unpublished,
    effects.CI_BOOTSTRAP: silent,
    effects.CI_RERUN: interrupted,
    effects.UPSTREAM_BRANCH: building,
    effects.SUBMISSION_PACKAGE: preparing,
}


class TestFixtures(unittest.TestCase):
    def test_every_record_is_a_valid_record_of_its_state(self):
        for make in (*DUE.values(), lambda: unpublished("agent_running"),
                     lambda: unpublished("waiting_ci"), testing):
            rec = make()
            with self.subTest(state=engine.state_key(rec)):
                schemas.validate("contribution", rec)
                self.assertIn(engine.state_key(rec), lifecycle.LIFECYCLE)


# --------------------------------------------------------------------------
# What is due


class TestDue(unittest.TestCase):
    def due(self, rec, pol=OPEN, now=T, **kwargs):
        return effects.due(rec, pol, now, **kwargs)

    def test_each_state_names_its_one_effect(self):
        for effect, make in DUE.items():
            with self.subTest(effect=effect):
                self.assertEqual(self.due(make()), effect)
        # A development PR is due in every state that opens one.
        self.assertEqual(set(dev_pr.OPEN_STATES),
                         {"development.fix_needed", "development.agent_running",
                          "development.waiting_ci"})
        for activity in ("fix_needed", "agent_running", "waiting_ci"):
            with self.subTest(activity=activity):
                self.assertEqual(self.due(unpublished(activity)), effects.DEVELOPMENT_PR)
        # The rerun is requested in both states that rerun interrupted CI.
        handoff_wait = testing(ci_rerun=ci_rerun.recorded(SHA_B, RUNS))
        self.assertEqual(lifecycle.submission_step(handoff_wait), lifecycle.STEP_TESTS)
        self.assertEqual(self.due(handoff_wait), effects.CI_RERUN)
        self.assertEqual(effects.HANDOFF_EFFECTS,
                         {lifecycle.STEP_UPSTREAM_BRANCH: effects.UPSTREAM_BRANCH,
                          lifecycle.STEP_PACKAGE: effects.SUBMISSION_PACKAGE})
        # The step of the record names the effect, and no other step has one.
        self.assertEqual([(lifecycle.submission_step(rec), effects.handoff_effect(rec))
                          for rec in (dict(building(), submission_rewrite_id=None), building(),
                                      testing(), preparing())],
                         [(lifecycle.STEP_REWRITE, None),
                          (lifecycle.STEP_UPSTREAM_BRANCH, effects.UPSTREAM_BRANCH),
                          (lifecycle.STEP_TESTS, None),
                          (lifecycle.STEP_PACKAGE, effects.SUBMISSION_PACKAGE)])
        # Outside `handoff.preparing` the fields of a step name no effect.
        for rec in (building(), preparing()):
            self.assertIsNone(effects.handoff_effect(dict(rec, activity="waiting_upstream_pr")))

    def test_a_state_without_an_effect_names_none(self):
        for rec in (contribution(),                                   # CI awaited on its PR
                    contribution(activity="fix_needed"),              # a task is due
                    contribution(phase="planning", activity="idle"),
                    contribution(phase="queued", activity="provisioning", fork=None),
                    awaiting_submission(),
                    testing(),                                        # the tests are awaited
                    dict(building(), submission_rewrite_id=None),             # the rewrite is due
                    contribution(phase="parked", activity="idle")):
            with self.subTest(state=engine.state_key(rec)):
                self.assertIsNone(self.due(rec))

    def test_nothing_is_due_under_a_read_only_policy(self):
        for effect, make in DUE.items():
            with self.subTest(effect=effect):
                self.assertIsNone(self.due(make(), policy(read_only=True)))
                # A policy that does not say is read-only.
                unsaid = {k: v for k, v in OPEN.items() if k != "read_only"}
                self.assertIsNone(self.due(make(), unsaid))

    def test_nothing_is_due_while_paused(self):
        for effect, make in DUE.items():
            with self.subTest(effect=effect):
                held = dict(make(), paused=True, paused_at=NOW, paused_by="human",
                            paused_reason="x")
                self.assertIsNone(self.due(held))

    def test_nothing_is_due_without_a_recorded_fork(self):
        for effect, make in DUE.items():
            rec = make()
            for name, fork in (("no fork", None),
                               ("no name", dict(rec["fork"], name=None)),
                               ("no repository id", dict(rec["fork"], repository_id=None))):
                with self.subTest(effect=effect, fork=name):
                    self.assertIsNone(self.due(dict(rec, fork=fork)))

    def test_spent_github_failures_attempt_no_counted_effect(self):
        for effect in (effects.DEVELOPMENT_PR, effects.UPSTREAM_BRANCH,
                       effects.SUBMISSION_PACKAGE):
            rec = DUE[effect]()
            with self.subTest(effect=effect):
                self.assertFalse(effects.calls_spent(rec, OPEN))
                almost = dict(rec, budget=dict(rec["budget"],
                                               github_failures=counted(LIMIT - 1)))
                self.assertEqual(self.due(almost), effect)
                self.assertTrue(effects.calls_spent(spent(rec), OPEN))
                self.assertIsNone(self.due(spent(rec)))
        for activity in ("agent_running", "waiting_ci"):
            self.assertIsNone(self.due(spent(unpublished(activity))))
        # The effects that are not counted in `github_failures` stay due.
        for effect in (effects.CI_BOOTSTRAP, effects.CI_RERUN):
            with self.subTest(effect=effect):
                self.assertEqual(self.due(spent(DUE[effect]())), effect)

    def test_a_spent_task_total_opens_no_pr_before_a_task(self):
        rec = unpublished()
        limit = lifecycle.budget_limit("task_total", OPEN)
        exhausted = dict(rec, budget=dict(rec["budget"], attempts_used=limit))
        self.assertTrue(engine.task_total_spent(exhausted, OPEN))
        self.assertIsNone(self.due(exhausted))
        # Only `development.fix_needed` exhausts `task_total` by a row of
        # its own.
        waiting = unpublished("waiting_ci")
        waiting = dict(waiting, budget=dict(waiting["budget"], attempts_used=limit))
        self.assertEqual(self.due(waiting), effects.DEVELOPMENT_PR)

    def test_an_expired_rewrite_builds_no_upstream_branch(self):
        rec = building()
        self.assertEqual(self.due(rec, evidence=rewrite()), effects.UPSTREAM_BRANCH)
        days = handoff.artifact_retention_days()
        old = rewrite((T - timedelta(days=days)).isoformat())
        self.assertTrue(handoff.rewrite_expired(rec, old, T))
        self.assertIsNone(self.due(rec, evidence=old))
        # The package is posted from committed state and the fork: an old
        # rewrite does not hold it back.
        self.assertEqual(self.due(preparing(), evidence=old), effects.SUBMISSION_PACKAGE)

    def test_a_handoff_effect_needs_the_approval(self):
        for make in (building, preparing):
            with self.subTest(state=engine.state_key(make())):
                self.assertIsNone(self.due(dict(make(), handoff_approval=None)))

    def test_no_package_without_the_issue_token(self):
        self.assertIsNone(self.due(preparing(), package=False))
        self.assertEqual(self.due(building(), package=False), effects.UPSTREAM_BRANCH)

    def test_a_pending_rerun_comes_first_in_the_states_that_rerun(self):
        asked = ci_rerun.recorded(SHA_A, RUNS)
        # In the states that rerun interrupted CI it is the one effect, also
        # where CI would otherwise be started or a PR opened.
        self.assertEqual(self.due(silent(ci_rerun=asked)), effects.CI_RERUN)
        self.assertEqual(self.due(unpublished("waiting_ci", ci_rerun=asked)), effects.CI_RERUN)
        self.assertEqual(self.due(spent(unpublished("waiting_ci", ci_rerun=asked))),
                         effects.CI_RERUN)
        # A rerun asked for in a state the record has left is not made: the
        # effect of the state it is in now is.
        for effect, make in ((effects.DEVELOPMENT_PR, unpublished),
                             (effects.UPSTREAM_BRANCH, building),
                             (effects.SUBMISSION_PACKAGE, preparing),
                             (effects.DEVELOPMENT_PR,
                              lambda **over: unpublished("agent_running", **over)),
                             (None, lambda **over: contribution(activity="fix_needed", **over)),
                             (None, awaiting_submission)):
            rec = make(ci_rerun=asked)
            with self.subTest(state=engine.state_key(rec)):
                self.assertEqual(self.due(rec), effect)
        # A rerun whose attempts are recorded is not pending.
        done = ci_rerun.recorded(SHA_A, [dict(RUNS[0], run_attempt=2)])
        self.assertEqual(self.due(unpublished(ci_rerun=done)), effects.DEVELOPMENT_PR)
        self.assertIsNone(self.due(contribution(ci_rerun=done)))


class TestPrHeadDue(unittest.TestCase):
    def test_the_head_a_worker_run_pushed(self):
        rec = unpublished("agent_running")
        self.assertEqual(effects.pr_head_due(rec, SHA_B), SHA_B)
        # The recorded head is not a pushed one, nor is the base, nor a
        # branch that could not be read.
        for head in (SHA_A, SHA_C, None):
            with self.subTest(head=head):
                self.assertIsNone(effects.pr_head_due(rec, head))

    def test_the_head_on_the_branch_before_a_task_or_while_ci_is_awaited(self):
        for activity in ("fix_needed", "waiting_ci"):
            rec = unpublished(activity)
            with self.subTest(activity=activity):
                self.assertEqual(effects.pr_head_due(rec, SHA_B), SHA_B)
                self.assertEqual(effects.pr_head_due(rec, SHA_A), SHA_A)
                # Without a read of the branch, the recorded head.
                self.assertEqual(effects.pr_head_due(rec, None), SHA_A)
                # The base has nothing to show in a PR.
                self.assertIsNone(effects.pr_head_due(rec, SHA_C))
                at_base = dict(rec, fork=dict(rec["fork"], head_sha=SHA_C))
                self.assertIsNone(effects.pr_head_due(at_base, None))

    def test_only_a_record_without_a_pr_in_a_state_that_opens_one(self):
        for activity in ("fix_needed", "agent_running", "waiting_ci"):
            rec = unpublished(activity)
            recorded = dict(rec, fork=dict(rec["fork"], pr_number=4))
            self.assertIsNone(effects.pr_head_due(recorded, SHA_B))
            unprovisioned = dict(rec, fork=dict(rec["fork"], repository_id=None))
            self.assertIsNone(effects.pr_head_due(unprovisioned, SHA_B))
            self.assertIsNone(effects.pr_head_due(dict(rec, fork=None), SHA_B))
        for rec in (unpublished("waiting_human"), building(), preparing()):
            rec = dict(rec, fork=dict(rec["fork"], pr_number=None))
            with self.subTest(state=engine.state_key(rec)):
                self.assertIsNone(effects.pr_head_due(rec, SHA_B))

    def test_the_controller_names_the_same_head(self):
        """``controller.pushed_head_without_pr`` decides the same from the
        reads of the tick, so the tick waits for exactly the PR the pass
        opens."""
        for activity in ("fix_needed", "agent_running"):
            rec = unpublished(activity)
            for head in (SHA_A, SHA_B, SHA_C, None):
                with self.subTest(activity=activity, head=head):
                    self.assertEqual(controller.pushed_head_without_pr(rec, head, head),
                                     effects.pr_head_due(rec, head))


class TestBootstrapDue(unittest.TestCase):
    def test_a_silent_recorded_pr_after_the_wait(self):
        self.assertTrue(effects.bootstrap_due(silent(), T))
        self.assertTrue(effects.bootstrap_due(silent(600), T))
        self.assertFalse(effects.bootstrap_due(silent(effects.CI_BOOTSTRAP_MINUTES - 1), T))

    def test_what_holds_it_back(self):
        cases = {
            "no PR": dict(silent(), fork=dict(silent()["fork"], pr_number=None)),
            "no head": dict(silent(), fork=dict(silent()["fork"], head_sha=None)),
            "CI evidence": silent(last_ci_evidence_id="ci-2-7-1"),
            "started on this head": silent(ci_bootstrap_head=SHA_A),
            "a pending rerun": silent(ci_rerun=ci_rerun.recorded(SHA_A, RUNS)),
            "another state": silent(activity="fix_needed"),
            "handoff": testing(last_ci_evidence_id=None,
                               updated_at=(T - timedelta(hours=5)).isoformat()),
            "no time": {k: v for k, v in silent().items() if k != "updated_at"},
            "a malformed time": silent() | {"updated_at": "yesterday"},
        }
        for name, rec in cases.items():
            with self.subTest(case=name):
                self.assertFalse(effects.bootstrap_due(rec, T))

    def test_ci_is_started_once_per_head(self):
        # CI was started on an earlier head: the new head gets its own start.
        self.assertTrue(effects.bootstrap_due(silent(ci_bootstrap_head=SHA_B), T))
        self.assertFalse(effects.bootstrap_due(silent(ci_bootstrap_head=SHA_A), T))


# --------------------------------------------------------------------------
# The pass


class Reader:
    """The reads of the pass itself: the development branch and the workflow
    runs of a head."""

    def __init__(self, branch=SHA_B, runs=(), fail=None):
        self.branch, self.runs, self.fail = branch, list(runs), fail
        self.calls: list[str] = []

    def paginate_all(self, path, *, key=None, **_kwargs):
        return self.get(path)[key]

    def get(self, path):
        self.calls.append(path)
        if self.fail:
            raise self.fail
        if "/branches/" in path:
            name = path.rsplit("/", 1)[1]
            if self.branch is None:
                raise collect.CollectError(f"GET {path}: HTTP 404")
            return {"name": name, "commit": {"sha": self.branch,
                                             "commit": {"tree": {"sha": "d" * 40}},
                                             "parents": []}}
        if "/actions/runs?head_sha=" in path:
            return {"workflow_runs": self.runs}
        if path.endswith("/actions/workflows?per_page=100"):
            return {"total_count": 0, "workflows": []}
        raise AssertionError(f"unexpected read {path}")


class Mint:
    """``mint(permissions, repositories)`` of the pass, and every call."""

    def __init__(self, error=None):
        self.calls: list[tuple[dict, list[str]]] = []
        self.error = error

    def __call__(self, permissions, repositories):
        self.calls.append((permissions, repositories))
        if self.error:
            raise self.error
        return f"token-{len(self.calls)}"


def opened(number=4, **over):
    """What ``dev_pr.open_pr`` returns for a PR it read back."""
    done = {"repository": FORK, "repository_id": 2, "pr_id": 77, "pr_number": number,
            "pr_url": f"https://github.com/{FORK}/pull/{number}", "head_sha": SHA_B,
            "base_ref": "main", "adopted": False, "enabled_workflows": [],
            "disabled_workflows": []}
    done.update(over)
    return done


def built(**over):
    done = {"clean_head": SHA_B, "series_head": SHA_A, "written": True,
            "ci_dispatch": handoff.NOT_NEEDED}
    done.update(over)
    return done


class PassCase(unittest.TestCase):
    def run_pass(self, *records, reader=None, mint=None, evidence=None, pol=OPEN,
                 issue_api=None, **kwargs):
        self.reader = reader or Reader()
        self.mint = mint or Mint()
        return effects.run(self.reader, list(records), evidence or {}, pol, self.mint, now=T,
                           issue_api=issue_api, **kwargs)

    def assert_one_mint_for_the_fork(self):
        self.assertEqual(self.mint.calls, [(effects.FORK_PERMISSIONS, ["proj"])])


class TestRun(PassCase):
    def test_nothing_due_mints_nothing(self):
        records = [contribution(), contribution(phase="planning", activity="idle"),
                   awaiting_submission()]
        self.assertEqual(self.run_pass(*records), {})
        # Only the workflows of a fork whose development CI is observed are
        # read, for one a later commit made safe (`effects.workflows_due`).
        self.assertEqual((self.reader.calls, self.mint.calls),
                         ([f"/repos/{FORK}/actions/workflows?per_page=100"] * 2, []))
        self.reader.calls.clear()
        # Nor under a read-only policy, whatever is due.
        self.assertEqual(self.run_pass(*(make() for make in DUE.values()),
                                       pol=policy(read_only=True),
                                       issue_api=object()), {})
        self.assertEqual((self.reader.calls, self.mint.calls), ([], []))

    def test_the_fork_token_names_exactly_what_an_effect_writes(self):
        self.assertEqual(effects.FORK_PERMISSIONS,
                         {"contents": "write", "workflows": "write", "pull_requests": "write",
                          "actions": "write"})

    def test_the_development_pr_of_the_head_on_the_branch(self):
        rec = unpublished()
        with mock.patch.object(dev_pr, "open_pr", return_value=opened(
                adopted=True, enabled_workflows=["ci.yml"], superseded_prs=[3],
                kept_branches=[])) as open_pr:
            out = self.run_pass(rec)
        self.assertEqual(self.reader.calls, [f"/repos/{FORK}/branches/riscv64-dev"])
        # The PR is opened for the head the pass read, with the minted token.
        open_pr.assert_called_once_with(rec, SHA_B, "token-1")
        self.assert_one_mint_for_the_fork()
        self.assertEqual(out, {rec["contribution_id"]: {
            "effect": effects.DEVELOPMENT_PR, "status": effects.CONFIRMED,
            "contribution_id": rec["contribution_id"], "revision": rec["revision"],
            "state": "development.fix_needed", "head": SHA_B, "pr_number": 4, "adopted": True,
            # Only what the call changed is carried.
            "details": {"enabled_workflows": ["ci.yml"], "superseded_prs": [3]}}})

    def test_a_branch_with_nothing_to_show_makes_no_effect_and_mints_nothing(self):
        cases = {
            "the worker run pushed nothing yet": (unpublished("agent_running"), Reader(SHA_A)),
            "the branch is at the base": (unpublished(), Reader(SHA_C)),
            "the branch of a running task is gone": (unpublished("agent_running"),
                                                     Reader(None)),
        }
        for name, (rec, reader) in cases.items():
            with self.subTest(case=name), \
                    mock.patch.object(dev_pr, "open_pr", side_effect=self.fail):
                self.assertEqual(self.run_pass(rec, reader=reader), {})
                self.assertEqual(len(self.reader.calls), 1)
                self.assertEqual(self.mint.calls, [])

    def test_a_development_pr_that_already_exists_is_adopted_with_one_token(self):
        """The open PR that carries the contribution's marker is found by
        the read: it is adopted and nothing is written. The fork token, which
        also configures the inherited workflows of the fork, is minted
        once."""
        from tests.test_dev_pr import FakeApi, published

        rec = published()
        fork = FakeApi(rec, existing=True)
        with mock.patch.object(dev_pr, "Api", return_value=fork), \
                mock.patch.object(provisioning, "WriteApi", return_value=fork):
            out = self.run_pass(rec, reader=fork)[rec["contribution_id"]]
        self.assertEqual((out["status"], out["pr_number"], out["adopted"]),
                         (effects.CONFIRMED, 4, True))
        self.assertEqual(fork.writes, [])
        self.assertEqual(self.mint.calls, [(effects.FORK_PERMISSIONS, ["proj"])])

    def test_ci_is_started_on_a_head_without_a_run(self):
        rec = silent()
        with mock.patch.object(dev_pr, "bootstrap_ci",
                               return_value={"pr_number": 1, "reopened": True}) as bootstrap:
            out = self.run_pass(rec)
        self.assertEqual(self.reader.calls,
                         [f"/repos/{FORK}/actions/runs?head_sha={SHA_A}&event=pull_request&per_page=1"])
        bootstrap.assert_called_once_with(rec, "token-1")
        self.assert_one_mint_for_the_fork()
        self.assertEqual(out[rec["contribution_id"]], {
            "effect": effects.CI_BOOTSTRAP, "status": effects.CONFIRMED,
            "contribution_id": rec["contribution_id"], "revision": rec["revision"],
            "state": "development.waiting_ci", "head": SHA_A, "reopened": True})

    def test_a_head_that_has_a_run_is_left_alone_and_mints_nothing(self):
        with mock.patch.object(dev_pr, "bootstrap_ci", side_effect=self.fail):
            self.assertEqual(self.run_pass(silent(), reader=Reader(runs=[{"id": 9}])), {})
        self.assertEqual((len(self.reader.calls), self.mint.calls), (1, []))

    def test_the_rerun_statuses(self):
        rec = interrupted()
        runs = [dict(RUNS[0], run_attempt=2)]
        for receipt, status in (("rerun", effects.CONFIRMED), ("stale", effects.STALE),
                                ("refused", effects.FAILED), ("unconfirmed", effects.FAILED)):
            with self.subTest(receipt=receipt), mock.patch.object(
                    ci_rerun, "rerun_interrupted",
                    return_value={"status": receipt,
                                  "runs": runs if receipt == "rerun" else []}) as rerun:
                sleep = mock.Mock()
                out = self.run_pass(rec, evidence={"e": {}}, sleep=sleep)[rec["contribution_id"]]
                self.assertEqual((out["effect"], out["status"], out["head"], out["revision"],
                                  out["state"]),
                                 (effects.CI_RERUN, status, SHA_A, rec["revision"],
                                  "development.waiting_ci"))
                if status == effects.CONFIRMED:
                    self.assertEqual(out["runs"], runs)
                else:
                    self.assertEqual(out["reason"], f"the rerun is {receipt}")
                # The rerun reads through the reader of the pass.
                kwargs = rerun.call_args.kwargs
                self.assertEqual(rerun.call_args.args, (rec, {"e": {}}))
                self.assertIs(kwargs["read_api"], self.reader)
                self.assertIs(kwargs["sleep"], sleep)
                self.assertEqual(self.mint.calls, [])     # the fake asked for none

    def test_a_rerun_that_already_landed_is_recorded_without_a_token(self):
        """The real read: every run is above the attempt it was at."""
        class Fork(Reader):
            def get(self, path):
                if path == f"/repos/{FORK}":
                    return {"id": 2, "full_name": FORK, "default_branch": "main",
                            "parent": {"id": 1, "full_name": "example/proj"}}
                if path == f"/repos/{FORK}/actions/runs/5":
                    return {"id": 5, "head_sha": SHA_A, "run_attempt": 2, "status": "queued"}
                return super().get(path)

        rec = interrupted()
        with mock.patch.object(ci_rerun, "Api", side_effect=self.fail):
            out = self.run_pass(rec, reader=Fork(SHA_A))[rec["contribution_id"]]
        self.assertEqual((out["status"], out["runs"]),
                         (effects.CONFIRMED, [{"run_id": 5, "from_attempt": 1,
                                               "run_attempt": 2}]))
        self.assertEqual(self.mint.calls, [])

    def test_a_requested_rerun_mints_one_token_for_the_fork(self):
        class Fork(Reader):
            attempt = 1

            def get(self, path):
                if path == f"/repos/{FORK}":
                    return {"id": 2, "full_name": FORK, "default_branch": "main",
                            "parent": {"id": 1, "full_name": "example/proj"}}
                if path == f"/repos/{FORK}/actions/runs/5":
                    return {"id": 5, "head_sha": SHA_A, "run_attempt": self.attempt,
                            "status": "queued"}
                return super().get(path)

            def mutate(self, method, path):
                self.posts = [*getattr(self, "posts", []), (method, path)]
                self.attempt += 1

        rec, fork, tokens = interrupted(), Fork(SHA_A), []

        def writer(token=None, reader=None):
            tokens.append(token)
            return fork

        with mock.patch.object(ci_rerun, "Api", writer):
            out = self.run_pass(rec, reader=fork, sleep=lambda _s: None)[rec["contribution_id"]]
        self.assertEqual((out["status"], out["runs"][0]["run_attempt"]), (effects.CONFIRMED, 2))
        self.assertEqual(fork.posts,
                         [("POST", f"/repos/{FORK}/actions/runs/5/rerun-failed-jobs")])
        self.assertEqual(tokens, ["token-1"])
        self.assert_one_mint_for_the_fork()

    def test_the_upstream_branch(self):
        rec = building()

        def build(record, evidence, *, read_api, mint, wait):
            self.assertIs(read_api, self.reader)
            self.assertIsNone(wait)
            # The effect asks for its token at each write: one is minted.
            self.assertEqual((mint(), mint(), mint()), ("token-1",) * 3)
            return built(ci_dispatch=handoff.DISPATCHED, ci_workflow="ci.yml", ci_run_id="88")

        with mock.patch.object(handoff, "build_upstream_branch", side_effect=build):
            out = self.run_pass(rec, evidence=rewrite())[rec["contribution_id"]]
        self.assert_one_mint_for_the_fork()
        self.assertEqual(out, {
            "effect": effects.UPSTREAM_BRANCH, "status": effects.CONFIRMED,
            "contribution_id": rec["contribution_id"], "revision": rec["revision"],
            "state": "handoff.preparing", "clean_head": SHA_B, "series_head": SHA_A,
            "written": True,
            "ci_dispatch": {"head_sha": SHA_B, "dispatched": True, "workflow": "ci.yml",
                            "run_id": 88,
                            "reason": "dispatched: the required workflow was dispatched on "
                                      "the upstream branch"}})

    def test_an_upstream_branch_already_in_place_mints_nothing(self):
        rec = building()
        with mock.patch.object(handoff, "build_upstream_branch",
                               return_value=built(written=False)):
            out = self.run_pass(rec, evidence=rewrite())[rec["contribution_id"]]
        self.assertEqual((out["status"], out["written"]), (effects.CONFIRMED, False))
        self.assertEqual(self.mint.calls, [])

    def test_what_the_upstream_branch_read_instead(self):
        rec = building()
        for error, status in ((handoff.HandoffInvalid("the series does not rebuild"),
                               effects.REPAIR),
                              (handoff.HandoffBlocked("a pull request is open"), effects.BLOCKED),
                              (handoff.HandoffError("push failed"), effects.FAILED)):
            with self.subTest(error=type(error).__name__), \
                    mock.patch.object(handoff, "build_upstream_branch", side_effect=error):
                out = self.run_pass(rec, evidence=rewrite())[rec["contribution_id"]]
                self.assertEqual((out["effect"], out["status"]),
                                 (effects.UPSTREAM_BRANCH, status))
                self.assertIn(str(error), out["reason"])

    def test_the_package_is_posted_with_the_issue_token_and_no_fork_token(self):
        rec, issue_api = preparing(), object()
        posted = {"comment_id": 31, "comment_url": "https://example.com/c/31",
                  "existing": False}
        with mock.patch.object(handoff, "post_package", return_value=posted) as post:
            out = self.run_pass(rec, evidence=rewrite(), issue_api=issue_api)
        post.assert_called_once_with(rec, rewrite(), read_api=self.reader, issue_api=issue_api)
        self.assertEqual(out[rec["contribution_id"]], {
            "effect": effects.SUBMISSION_PACKAGE, "status": effects.CONFIRMED,
            "contribution_id": rec["contribution_id"], "revision": rec["revision"],
            "state": "handoff.preparing", **posted})
        self.assertEqual(self.mint.calls, [])
        # A branch that moved off the clean head: nothing is posted.
        with mock.patch.object(handoff, "post_package",
                               side_effect=handoff.HandoffMoved("riscv64 moved")):
            out = self.run_pass(rec, issue_api=issue_api)[rec["contribution_id"]]
        self.assertEqual((out["status"], out["reason"]), (effects.MOVED, "riscv64 moved"))
        # Without the issue token no package is posted in this pass.
        with mock.patch.object(handoff, "post_package", side_effect=self.fail):
            self.assertEqual(self.run_pass(rec), {})

    def test_at_most_one_effect_per_contribution(self):
        """One record, one effect, one outcome: a record that waits for a
        rerun on a silent head gets the rerun and CI is not started too."""
        both = silent(ci_rerun=ci_rerun.recorded(SHA_A, RUNS, "ci-2-5-1"))
        self.assertTrue(effects.bootstrap_due(dict(both, ci_rerun=None), T))
        with mock.patch.object(ci_rerun, "rerun_interrupted",
                               return_value={"status": "rerun",
                                             "runs": [dict(RUNS[0], run_attempt=2)]}) as rerun, \
                mock.patch.object(dev_pr, "bootstrap_ci", side_effect=self.fail), \
                mock.patch.object(dev_pr, "open_pr", side_effect=self.fail):
            out = self.run_pass(both)
        self.assertEqual([o["effect"] for o in out.values()], [effects.CI_RERUN])
        self.assertEqual(rerun.call_count, 1)

    def test_every_contribution_gets_its_own_effect_and_its_own_token(self):
        def named(rec, number, project):
            return dict(rec, contribution_id=f"example--{project}/{number}",
                        fork=dict(rec["fork"], name=f"riseproject-upstreaming/{project}"))

        first, second = named(unpublished(), 1, "one"), named(unpublished("waiting_ci"), 2, "two")
        third = named(silent(), 3, "three")
        idle = named(contribution(), 4, "four")
        with mock.patch.object(dev_pr, "open_pr", return_value=opened()) as open_pr, \
                mock.patch.object(dev_pr, "bootstrap_ci",
                                  return_value={"reopened": True}) as bootstrap:
            out = self.run_pass(first, second, third, idle)
        self.assertEqual({cid: o["effect"] for cid, o in out.items()},
                         {"example--one/1": effects.DEVELOPMENT_PR,
                          "example--two/2": effects.DEVELOPMENT_PR,
                          "example--three/3": effects.CI_BOOTSTRAP})
        self.assertEqual((open_pr.call_count, bootstrap.call_count), (2, 1))
        # One token per effect, each restricted to the one fork of its record.
        self.assertEqual(self.mint.calls, [(effects.FORK_PERMISSIONS, ["one"]),
                                           (effects.FORK_PERMISSIONS, ["two"]),
                                           (effects.FORK_PERMISSIONS, ["three"])])
        self.assertEqual([call.args[2] for call in open_pr.call_args_list],
                         ["token-1", "token-2"])

    def test_every_outcome_names_the_revision_and_state_it_was_made_at(self):
        makers = {
            effects.DEVELOPMENT_PR: (unpublished, mock.patch.object(
                dev_pr, "open_pr", side_effect=dev_pr.DevPRError("x"))),
            effects.CI_BOOTSTRAP: (silent, mock.patch.object(
                dev_pr, "bootstrap_ci", return_value={"reopened": False})),
            effects.CI_RERUN: (interrupted, mock.patch.object(
                ci_rerun, "rerun_interrupted", return_value={"status": "stale", "runs": []})),
            effects.UPSTREAM_BRANCH: (building, mock.patch.object(
                handoff, "build_upstream_branch", side_effect=handoff.HandoffBlocked("x"))),
            effects.SUBMISSION_PACKAGE: (preparing, mock.patch.object(
                handoff, "post_package", side_effect=handoff.HandoffMoved("x"))),
        }
        for effect, (make, patch) in makers.items():
            rec = make(revision=7)
            with self.subTest(effect=effect), patch:
                [out] = self.run_pass(rec, evidence=rewrite(), issue_api=object()).values()
                self.assertEqual((out["effect"], out["contribution_id"], out["revision"],
                                  out["state"]),
                                 (effect, rec["contribution_id"], 7, engine.state_key(rec)))

    def test_an_unknown_effect_is_refused(self):
        with self.assertRaisesRegex(ValueError, "unknown effect"):
            effects.run_one(unpublished(), "force_push", reader=Reader(), evidence={},
                            mint=Mint())


class TestFailures(PassCase):
    """What a failed call becomes: a `failed` outcome or a `stale` one. A
    token that cannot be minted is a failed call of its one contribution."""

    def test_a_failed_mint_is_a_failed_outcome_of_its_contribution_only(self):
        def needs_token(*_args, mint, **_kwargs):
            return mint()

        patches = {
            effects.DEVELOPMENT_PR: (unpublished, mock.patch.object(
                dev_pr, "open_pr", side_effect=self.fail)),
            effects.CI_BOOTSTRAP: (silent, mock.patch.object(
                dev_pr, "bootstrap_ci", side_effect=self.fail)),
            effects.CI_RERUN: (interrupted, mock.patch.object(
                ci_rerun, "rerun_interrupted", side_effect=needs_token)),
            effects.UPSTREAM_BRANCH: (building, mock.patch.object(
                handoff, "build_upstream_branch", side_effect=needs_token)),
        }
        for effect, (make, patch) in patches.items():
            first = make()
            later = dict(unpublished(), contribution_id="example--later/2")
            stderr = io.StringIO()
            with self.subTest(effect=effect), patch, \
                    mock.patch.object(dev_pr, "open_pr", side_effect=self.fail), \
                    contextlib.redirect_stderr(stderr):
                out = self.run_pass(first, later, evidence=rewrite(),
                                    mint=Mint(app_token.MintError("the App has no installation")))
                # The pass went on: the next contribution was reached, and
                # each effect asked for its token once.
                self.assertEqual(list(out), [first["contribution_id"], later["contribution_id"]])
                self.assertEqual({o["status"] for o in out.values()}, {effects.FAILED})
                self.assertEqual(out[first["contribution_id"]]["effect"], effect)
                self.assertIn("MintError: the App has no installation",
                              out[first["contribution_id"]]["reason"])
                self.assertEqual(self.mint.calls, [(effects.FORK_PERMISSIONS, ["proj"])] * 2)
                lines = stderr.getvalue().splitlines()
                self.assertEqual(len(lines), 2)
                for line in lines:
                    self.assertTrue(line.startswith("::error title=App token::"), line)
                    self.assertIn("the workflow token is never used in its place", line)

    def test_any_other_exception_is_a_failed_outcome(self):
        rec = unpublished()
        errors = (dev_pr.DevPRError("development PR readback mismatch"),
                  collect.CollectError("GET /repos/x: HTTP 502"), OSError("connection reset"),
                  KeyError("number"), RuntimeError("boom"))
        for error in errors:
            with self.subTest(error=type(error).__name__), \
                    mock.patch.object(dev_pr, "open_pr", side_effect=error):
                out = self.run_pass(rec)[rec["contribution_id"]]
                self.assertEqual((out["effect"], out["status"], out["revision"], out["state"]),
                                 (effects.DEVELOPMENT_PR, effects.FAILED, rec["revision"],
                                  "development.fix_needed"))
                self.assertTrue(out["reason"].startswith(type(error).__name__ + ": "))
                self.assertNotIn("pr_number", out)

    def test_a_failed_read_of_the_development_branch_is_no_outcome(self):
        # No PR is known to be due: nothing was attempted, nothing is counted.
        reader = Reader(fail=collect.CollectError("GET x: HTTP 502"))
        self.assertEqual(self.run_pass(unpublished(), reader=reader), {})
        self.assertEqual(self.mint.calls, [])

    def test_a_failed_development_pr_names_the_head_it_was_for(self):
        rec = unpublished()
        with mock.patch.object(dev_pr, "open_pr", side_effect=dev_pr.DevPRError("HTTP 502")):
            out = self.run_pass(rec)[rec["contribution_id"]]
        self.assertEqual((out["effect"], out["status"], out["head"]),
                         (effects.DEVELOPMENT_PR, effects.FAILED, SHA_B))

    def test_a_failure_before_the_token_wrote_nothing(self):
        # The read of the runs of the head failed: no token, nothing written.
        rec = silent()
        reader = Reader(fail=collect.CollectError("GET x: HTTP 502"))
        out = self.run_pass(rec, reader=reader)[rec["contribution_id"]]
        self.assertEqual((out["effect"], out["status"], out["wrote"]),
                         (effects.CI_BOOTSTRAP, effects.FAILED, False))
        self.assertEqual(self.mint.calls, [])
        # A failure after the token may have written.
        with mock.patch.object(dev_pr, "bootstrap_ci", side_effect=dev_pr.DevPRError("x")):
            out = self.run_pass(rec)[rec["contribution_id"]]
        self.assertEqual((out["status"], out["wrote"]), (effects.FAILED, True))
        # A rerun says the same of its receipt.
        rec = interrupted()
        for asks, receipt in ((False, "unconfirmed"), (True, "refused")):
            def rerun(*_args, mint, asks=asks, receipt=receipt, **_kwargs):
                if asks:
                    mint()
                return {"status": receipt, "runs": []}

            with self.subTest(receipt=receipt), \
                    mock.patch.object(ci_rerun, "rerun_interrupted", side_effect=rerun):
                out = self.run_pass(rec, evidence={"e": {}})[rec["contribution_id"]]
                self.assertEqual((out["status"], out["wrote"]), (effects.FAILED, asks))

    def test_the_reason_is_one_bounded_line(self):
        rec = unpublished()
        hostile = "line one\nline two\t" + "x" * 2000
        with mock.patch.object(dev_pr, "open_pr", side_effect=dev_pr.DevPRError(hostile)):
            reason = self.run_pass(rec)[rec["contribution_id"]]["reason"]
        self.assertLessEqual(len(reason), 300)
        self.assertNotIn("\n", reason)
        self.assertNotIn("\t", reason)

    def test_a_failure_of_one_contribution_does_not_stop_the_next(self):
        first = unpublished()
        second = dict(unpublished(), contribution_id="example--other/2")
        with mock.patch.object(dev_pr, "open_pr",
                               side_effect=[dev_pr.DevPRError("x"), opened()]):
            out = self.run_pass(first, second)
        self.assertEqual([o["status"] for o in out.values()],
                         [effects.FAILED, effects.CONFIRMED])

    def test_a_record_that_does_not_hold_what_the_effect_needs_is_stale(self):
        rec = building()
        with mock.patch.object(handoff, "build_upstream_branch",
                               side_effect=lifecycle.TransitionError("no accepted rewrite")):
            out = self.run_pass(rec, evidence=rewrite())[rec["contribution_id"]]
        self.assertEqual((out["effect"], out["status"], out["reason"]),
                         (effects.UPSTREAM_BRANCH, effects.STALE, "no accepted rewrite"))
        # The real effect: the evidence of the rewrite is not an accepted
        # rewrite of the approved head, so nothing is read or minted.
        out = self.run_pass(rec, evidence=rewrite())[rec["contribution_id"]]
        self.assertEqual((out["status"], self.reader.calls, self.mint.calls),
                         (effects.STALE, [], []))
        self.assertIn("no accepted submission rewrite", out["reason"])


# --------------------------------------------------------------------------
# The fold of an outcome (``controller._fold_effect``, ``_effect_waits``)


def outcome(rec, effect, status=effects.CONFIRMED, **values):
    """The outcome of ``effect`` for ``rec`` as ``effects.run`` returns it."""
    return {"effect": effect, "status": status, "contribution_id": rec["contribution_id"],
            "revision": rec["revision"], "state": engine.state_key(rec), **values}


def pr_outcome(rec, number=4, head=SHA_B, **values):
    return outcome(rec, effects.DEVELOPMENT_PR, **{
        "head": head, "pr_number": number, "adopted": False, "details": {}, **values})


def failed(rec, effect, reason="DevPRError: development PR API HTTP 502"):
    return outcome(rec, effect, effects.FAILED, reason=reason)


def tick(rec, out=None, *, at=T, pol=OPEN, evidence=None, **inputs):
    """One controller tick that folds the outcome ``out`` of the pass for
    ``rec``."""
    made = {} if out is None else {rec["contribution_id"]: out}
    with contextlib.redirect_stderr(io.StringIO()):
        return controller.tick(
            contributions={"c": copy.deepcopy(rec)}, consumed={}, policy=pol,
            evidence=evidence,
            inputs=controller.Inputs(now=at, effects=made,
                                     **inputs))


def staged(result, kind):
    return [r for k, r in result.staged if k == kind]


def kinds(result):
    return [e["kind"] for e in staged(result, "events")]


def final(result, rec):
    return (staged(result, "contributions") or [rec])[-1]


class TestFoldDevelopmentPR(unittest.TestCase):
    def test_a_confirmed_pr_takes_the_row_and_records_the_number(self):
        for activity, target in (("fix_needed", "development.waiting_ci"),
                                 ("waiting_ci", "development.waiting_ci"),
                                 ("agent_running", "development.agent_running")):
            rec = unpublished(activity)
            rec["budget"] = dict(rec["budget"], github_failures=counted(LIMIT - 1))
            with self.subTest(activity=activity):
                result = tick(rec, pr_outcome(rec, adopted=True,
                                              details={"enabled_workflows": ["ci.yml"]}))
                self.assertEqual(result.report["effects"], [{
                    "contribution": rec["contribution_id"], "effect": effects.DEVELOPMENT_PR,
                    "status": effects.CONFIRMED, "folded": True,
                    "verb": "open_development_pr"}])
                event = staged(result, "events")[0]
                self.assertEqual((event["kind"], event["cause"]),
                                 ("open_development_pr",
                                  {"type": "tick", "id": f"development-pr-4-{SHA_B}"}))
                self.assertEqual({k: event["details"][k] for k in
                                  ("pr_number", "head", "adopted", "enabled_workflows")},
                                 {"pr_number": 4, "head": SHA_B, "adopted": True,
                                  "enabled_workflows": ["ci.yml"]})
                self.assertFalse(event["revision_bumped"])
                recorded = next(r for r in staged(result, "contributions")
                                if r["fork"]["pr_number"] is not None)
                self.assertEqual((engine.state_key(recorded), recorded["fork"]["pr_number"],
                                  recorded["revision"]), (target, 4, rec["revision"]))
                # The row starts `github_failures` again.
                self.assertEqual(recorded["budget"]["github_failures"],
                                 lifecycle.fresh_github_failures())
                self.assertEqual(final(result, rec)["fork"]["pr_number"], 4)

    def test_the_row_is_the_only_writer_of_the_pr_number(self):
        setters = {e.verb for e in lifecycle.table_edges()
                   if any(s.split("=")[0] in ("fork", "fork.pr_number")
                          for s in e.transition.effects.sets)}
        self.assertEqual(setters, {"open_development_pr", "provision_fork"})
        self.assertFalse(any("fork" in field.split(".")[0] for fields in
                             engine.BESIDE_ROW.values() for field in fields))
        for state in dev_pr.OPEN_STATES:
            edge = lifecycle.find_edge(state, "open_development_pr")
            self.assertEqual(edge.transition.trigger, lifecycle.Trigger.TICK)
        self.assertEqual({s for s in lifecycle.LIFECYCLE
                          if any(e.verb == "open_development_pr"
                                 for e in lifecycle.state_edges(s))}, set(dev_pr.OPEN_STATES))

    def test_the_row_needs_the_read_back(self):
        rec = unpublished()
        refused = engine.row_admitted(rec, "open_development_pr", policy=OPEN, now=NOW)
        self.assertIsNotNone(refused)
        self.assertIsNone(engine.row_admitted(rec, "open_development_pr", policy=OPEN, now=NOW,
                                              facts={"development_pr_read_back"}))

    def test_a_failed_call_takes_no_row_and_is_counted(self):
        rec = unpublished()
        for count in range(1, LIMIT):
            result = tick(rec, failed(rec, effects.DEVELOPMENT_PR))
            self.assertEqual(kinds(result), [])
            self.assertEqual(result.report["effects"], [{
                "contribution": rec["contribution_id"], "effect": effects.DEVELOPMENT_PR,
                "status": effects.FAILED, "folded": True, "github_failures": count,
                "reason": "DevPRError: development PR API HTTP 502"}])
            [counted] = staged(result, "contributions")
            self.assertEqual((engine.state_key(counted), counted["fork"]["pr_number"],
                              counted["revision"], counted["budget"]["github_failures"]["count"],
                              counted["pending_human_action"]),
                             ("development.fix_needed", None, rec["revision"], count, None))
            # No task is requested on a head no PR shows.
            self.assertEqual(result.requested_effects, [])
            # The count is what changed, and the next pass reads again.
            self.assertEqual(effects.due(counted, OPEN, T), effects.DEVELOPMENT_PR)
            rec = counted
        self.assertEqual(engine.BESIDE_ROW["github_call_failed"], ("budget.github_failures",))

    def test_spent_calls_wait_for_a_human(self):
        rec = unpublished()
        rec["budget"] = dict(rec["budget"], github_failures=counted(LIMIT - 1))
        # The last failed call is counted, and the same tick takes the row
        # into the human wait.
        result = tick(rec, failed(rec, effects.DEVELOPMENT_PR))
        self.assertEqual(kinds(result), ["exhaust_github_failures"])
        wait = final(result, rec)
        self.assertEqual(engine.state_key(wait), "development.waiting_human")
        self.assertEqual((wait["pending_human_action"]["kind"],
                          wait["pending_human_action"]["counter"],
                          wait["budget"]["github_failures"]["count"], wait["fork"]["pr_number"]),
                         (lifecycle.DEVELOPMENT_PR_NOT_OPENED, "github_failures", LIMIT, None))
        [event] = staged(result, "events")
        self.assertEqual((event["cause"]["id"], event["details"]["github_failures"]),
                         (f"github-failures-r{rec['revision']}", LIMIT))
        self.assertIn({"contribution": rec["contribution_id"],
                       "alert": "github_failures is spent without a read-back: "
                                "exhaust_github_failures"}, result.report["alerts"])
        # A record loaded with the count spent takes the row with no outcome.
        result = tick(spent(unpublished()))
        self.assertEqual(kinds(result), ["exhaust_github_failures"])
        self.assertEqual(result.report["effects"], [])

    def test_the_exhaustion_needs_a_head_whose_pr_is_due(self):
        # A recorded PR: nothing waits for a development PR, whatever the count.
        recorded = spent(contribution(activity="fix_needed"))
        self.assertNotIn("exhaust_github_failures", kinds(tick(recorded)))
        rec = spent(unpublished())
        self.assertIsNotNone(engine.row_admitted(rec, "exhaust_github_failures",
                                                 policy=OPEN, now=NOW))
        self.assertIsNone(engine.row_admitted(rec, "exhaust_github_failures",
                                              policy=OPEN, now=NOW,
                                              facts={"development_pr_due"}))
        # Within the budget the same fact does not take the row.
        self.assertIsNotNone(engine.row_admitted(unpublished(), "exhaust_github_failures",
                                                 policy=OPEN, now=NOW,
                                                 facts={"development_pr_due"}))
        # A branch at the base has no head to show: the task is requested.
        at_base = spent(unpublished())
        at_base["fork"] = dict(at_base["fork"], head_sha=SHA_C)
        self.assertEqual(kinds(tick(at_base)), ["request_patch"])

    def test_the_exhaustion_is_decided_from_the_head_the_effect_read(self):
        # The recorded head is the base, and the branch holds another head
        # whose PR the effect could not open: the last failed call takes the
        # row for the head the effect read.
        rec = unpublished()
        rec["fork"] = dict(rec["fork"], head_sha=SHA_C)
        rec["budget"] = dict(rec["budget"], github_failures=counted(LIMIT - 1))
        result = tick(rec, failed(rec, effects.DEVELOPMENT_PR) | {"head": SHA_B})
        self.assertEqual(kinds(result), ["exhaust_github_failures"])

    def test_a_ci_wait_without_a_pr_waits_for_a_human_when_spent(self):
        rec = unpublished("waiting_ci")
        rec["budget"] = dict(rec["budget"], github_failures=counted(LIMIT - 1))
        result = tick(rec, failed(rec, effects.DEVELOPMENT_PR))
        self.assertEqual(kinds(result), ["exhaust_github_failures"])
        wait = final(result, rec)
        pending = wait["pending_human_action"]
        self.assertEqual((engine.state_key(wait), pending["kind"], pending["counter"]),
                         ("development.waiting_human", lifecycle.DEVELOPMENT_PR_NOT_OPENED,
                          "github_failures"))
        # The row leaves a state whose invariant the record breaks: it is one
        # of the rows that heal it.
        self.assertIn("exhaust_github_failures", lifecycle.INVARIANTS["dev_pr"].heal)

    def test_a_task_waits_for_the_pr_of_the_head(self):
        """`development.fix_needed` requests no task on a head no PR shows:
        the PR is opened first, and the task is allocated once it is
        recorded."""
        rec = unpublished()
        result = tick(rec)
        self.assertEqual((kinds(result), result.requested_effects), ([], []))
        self.assertIn({"contribution": rec["contribution_id"],
                       "why": f"the development PR of {SHA_A} is opened first"},
                      result.report["deferred"])
        self.assertEqual(lifecycle.NO_DEVELOPMENT_PR_DUE,
                         "no published head awaits its development PR")
        guarded = [e.verb for e in lifecycle.state_edges("development.fix_needed")
                   if lifecycle.NO_DEVELOPMENT_PR_DUE in e.transition.guard]
        self.assertIn("request_patch", guarded)
        self.assertIn("request_repair", guarded)
        # The row is refused while the fact is asserted, and only then.
        self.assertIsNone(engine.row_admitted(rec, "request_patch", policy=OPEN, now=NOW,
                                              facts=controller.ALLOCATION_FACTS))
        why = engine.row_admitted(rec, "request_patch", policy=OPEN, now=NOW,
                                  facts=controller.ALLOCATION_FACTS | {"development_pr_due"})
        self.assertEqual(why.detail, "a published head has no development PR")

    def test_an_outcome_of_another_revision_or_state_changes_nothing(self):
        rec = unpublished()
        cases = {
            "another revision": pr_outcome(rec) | {"revision": rec["revision"] + 1},
            "another state": pr_outcome(rec) | {"state": "development.agent_running"},
            "a failed call of another revision": failed(rec, effects.DEVELOPMENT_PR)
            | {"revision": rec["revision"] - 1},
            "no revision": {k: v for k, v in pr_outcome(rec).items() if k != "revision"},
        }
        for name, out in cases.items():
            with self.subTest(case=name):
                result = tick(rec, out)
                self.assertEqual((staged(result, "events"), staged(result, "contributions")),
                                 ([], []))
                [report] = result.report["effects"]
                self.assertEqual((report["contribution"], report["effect"], report["status"],
                                  report["folded"]),
                                 (rec["contribution_id"], effects.DEVELOPMENT_PR,
                                  out["status"], False))

    def test_no_outcome_is_folded_while_paused(self):
        rec = dict(unpublished(), paused=True, paused_at=NOW, paused_by="human",
                   paused_reason="x")
        for out in (pr_outcome(rec), failed(rec, effects.DEVELOPMENT_PR)):
            with self.subTest(status=out["status"]):
                result = tick(rec, out)
                self.assertEqual((staged(result, "events"), staged(result, "contributions")),
                                 ([], []))
                self.assertFalse(result.report["effects"][0]["folded"])
        # Nor is the wait entered while paused.
        self.assertEqual(tick(spent(rec)).staged, [])

    def test_an_outcome_of_an_unknown_contribution_is_ignored(self):
        rec = unpublished()
        other = pr_outcome(dict(rec, contribution_id="example--gone/9"))
        with contextlib.redirect_stderr(io.StringIO()):
            result = controller.tick(
                contributions={"c": copy.deepcopy(rec)}, consumed={}, policy=OPEN,
                inputs=controller.Inputs(now=T,
                                         effects={"example--gone/9": other}))
        self.assertEqual((result.report["effects"], staged(result, "events")), ([], []))


class TestFoldBesideTheTable(unittest.TestCase):
    """CI started or rerun on a head is recorded beside the table: no row,
    no event, and no count of `github_failures`."""

    def test_a_ci_start_records_the_head_it_was_made_on(self):
        rec = silent()
        result = tick(rec, outcome(rec, effects.CI_BOOTSTRAP, head=SHA_A, reopened=True))
        self.assertEqual(kinds(result), [])
        self.assertEqual(result.report["effects"], [{
            "contribution": rec["contribution_id"], "effect": effects.CI_BOOTSTRAP,
            "status": effects.CONFIRMED, "folded": True, "verb": "ci_bootstrap_recorded"}])
        [recorded] = staged(result, "contributions")
        self.assertEqual((recorded["ci_bootstrap_head"], engine.state_key(recorded),
                          recorded["revision"]),
                         (SHA_A, "development.waiting_ci", rec["revision"]))
        self.assertEqual(engine.BESIDE_ROW["ci_bootstrap_recorded"], ("ci_bootstrap_head",))
        # Once per head: the next pass starts nothing on it.
        later = T + timedelta(hours=1)
        self.assertFalse(effects.bootstrap_due(recorded, later))
        self.assertIsNone(effects.due(recorded, OPEN, later))

    def test_a_failed_ci_start_is_recorded_too_and_alerts(self):
        rec = silent()
        result = tick(rec, failed(rec, effects.CI_BOOTSTRAP) | {"head": SHA_A})
        self.assertEqual(kinds(result), [])
        [recorded] = staged(result, "contributions")
        self.assertEqual(recorded["ci_bootstrap_head"], SHA_A)
        # Not counted in `github_failures`: the head waits for a run, then for
        # a human (`require_head_ci`).
        self.assertEqual(recorded["budget"]["github_failures"]["count"], 0)
        self.assertNotIn("github_failures", result.report["effects"][0])
        self.assertTrue(result.report["effects"][0]["folded"])
        self.assertTrue(any("CI could not be started" in a["alert"]
                            for a in result.report["alerts"]))
        # A failure that names no head records the recorded one.
        result = tick(rec, failed(rec, effects.CI_BOOTSTRAP))
        self.assertEqual(staged(result, "contributions")[0]["ci_bootstrap_head"], SHA_A)

    def test_a_ci_start_or_rerun_that_failed_before_its_token_is_not_spent(self):
        for rec, effect in ((silent(), effects.CI_BOOTSTRAP), (interrupted(), effects.CI_RERUN)):
            with self.subTest(effect=effect):
                result = tick(rec, failed(rec, effect) | {"head": SHA_A, "wrote": False})
                # The record is unchanged: the next pass reads again.
                self.assertEqual((kinds(result), staged(result, "contributions")), ([], []))
                self.assertFalse(result.report["effects"][0]["folded"])

    def test_a_rerun_records_the_attempts_read_back(self):
        rec = interrupted()
        runs = [{"run_id": 5, "from_attempt": 1, "run_attempt": 2}]
        result = tick(rec, outcome(rec, effects.CI_RERUN, head=SHA_A, runs=runs))
        self.assertEqual(kinds(result), [])
        self.assertEqual(result.report["effects"], [{
            "contribution": rec["contribution_id"], "effect": effects.CI_RERUN,
            "status": effects.CONFIRMED, "folded": True, "verb": "ci_rerun_recorded"}])
        [recorded] = staged(result, "contributions")
        # The evidence that asked for the rerun is kept with the attempts.
        self.assertEqual(recorded["ci_rerun"], {"head_sha": SHA_A, "evidence_id": "ci-2-5-1",
                                                "runs": runs})
        self.assertIsNone(ci_rerun.pending(recorded))
        # A snapshot that still shows the old attempt decides nothing.
        self.assertTrue(ci_rerun.awaited(recorded, SHA_A, {5: 1}))
        self.assertFalse(ci_rerun.awaited(recorded, SHA_A, {5: 2}))
        self.assertEqual(engine.BESIDE_ROW["ci_rerun_recorded"], ("ci_rerun",))

    def test_a_rerun_that_failed_or_is_stale_is_cleared(self):
        rec = interrupted()
        for status in (effects.FAILED, effects.STALE):
            with self.subTest(status=status):
                result = tick(rec, outcome(rec, effects.CI_RERUN, status, head=SHA_A,
                                           reason="the rerun is unconfirmed"))
                self.assertEqual(kinds(result), [])
                [cleared] = staged(result, "contributions")
                # The next observation of the interrupted jobs asks again,
                # within `test_reruns`.
                self.assertIsNone(cleared["ci_rerun"])
                self.assertEqual(cleared["budget"]["github_failures"]["count"], 0)
                [report] = result.report["effects"]
                self.assertEqual((report["folded"], report["reason"]),
                                 (True, "the rerun is unconfirmed"))
                self.assertNotIn("github_failures", report)

    def test_only_the_counted_effects_charge_github_failures(self):
        self.assertEqual(controller.COUNTED_EFFECTS,
                         {effects.DEVELOPMENT_PR, effects.UPSTREAM_BRANCH,
                          effects.SUBMISSION_PACKAGE})
        self.assertEqual(lifecycle.BESIDE_BUDGETS, {"github_failures"})


class TestFoldHandoff(unittest.TestCase):
    DISPATCH = {"head_sha": SHA_B, "dispatched": False, "workflow": None, "run_id": None,
                "reason": "not_needed: the clean head has the tree of the candidate head"}

    def test_a_branch_read_back_takes_confirm_clean_head(self):
        rec = spent(building())
        rec["budget"]["github_failures"] = counted(LIMIT - 1)
        result = tick(rec, outcome(rec, effects.UPSTREAM_BRANCH, clean_head=SHA_B, written=True,
                                   ci_dispatch=self.DISPATCH), evidence=rewrite())
        self.assertEqual(kinds(result)[0], "confirm_clean_head")
        self.assertEqual(result.report["effects"][0]["verb"], "confirm_clean_head")
        confirmed = staged(result, "contributions")[0]
        self.assertEqual((engine.state_key(confirmed), lifecycle.submission_step(confirmed),
                          confirmed["clean_head_sha"],
                          confirmed["clean_head_ci_since"], confirmed["clean_head_ci_dispatch"]),
                         ("handoff.preparing", lifecycle.STEP_TESTS, SHA_B, NOW, self.DISPATCH))
        self.assertEqual(confirmed["budget"]["github_failures"]["count"], 0)
        event = staged(result, "events")[0]
        self.assertEqual((event["cause"]["id"], event["details"]["head"],
                          event["details"]["written"]),
                         (f"upstream-branch-{SHA_B}", SHA_B, True))

    def test_what_the_branch_effect_read_instead(self):
        rec = building()
        for status, verb, target in (
                (effects.REPAIR, "return_for_repair", "development.fix_needed"),
                (effects.BLOCKED, "require_branch_intervention", "handoff.waiting_human")):
            with self.subTest(status=status):
                result = tick(rec, outcome(rec, effects.UPSTREAM_BRANCH, status,
                                           reason="what was read"), evidence=rewrite())
                self.assertEqual(kinds(result)[0], verb)
                after = staged(result, "contributions")[0]
                self.assertEqual(engine.state_key(after), target)
                self.assertEqual(staged(result, "events")[0]["details"]["reason"],
                                 "what was read")
                self.assertEqual(result.report["effects"][0]["verb"], verb)
                # Neither is a failed call.
                self.assertEqual(after["budget"]["github_failures"]["count"], 0)

    def test_a_package_read_back_takes_confirm_submission_package(self):
        rec = preparing()
        result = tick(rec, outcome(rec, effects.SUBMISSION_PACKAGE, comment_id=31,
                                   comment_url="https://example.com/c/31", existing=False))
        self.assertEqual(kinds(result)[0], "confirm_submission_package")
        posted = staged(result, "contributions")[0]
        self.assertEqual(engine.state_key(posted), "handoff.waiting_upstream_pr")
        self.assertEqual(posted["handoff_request"],
                         {"command_id": "package-comment-31", "head": SHA_B,
                          "revision": rec["revision"],
                          "comment_url": "https://example.com/c/31"})
        self.assertEqual(posted["pending_human_action"]["kind"], "open_upstream_pr")
        event = staged(result, "events")[0]
        self.assertEqual((event["details"]["package_url"], event["details"]["existing"]),
                         ("https://example.com/c/31", False))

    def test_a_moved_upstream_branch_returns_for_repair(self):
        rec = preparing()
        result = tick(rec, outcome(rec, effects.SUBMISSION_PACKAGE, effects.MOVED,
                                   reason="riscv64 moved"), evidence=rewrite())
        self.assertEqual(kinds(result)[0], "return_for_repair")
        self.assertEqual(engine.state_key(staged(result, "contributions")[0]),
                         "development.fix_needed")

    def test_failed_and_stale_calls_are_counted_until_the_human_wait(self):
        for make, effect, verb, pending in (
                (building, effects.UPSTREAM_BRANCH, "exhaust_github_failures",
                 "upstream_branch_failed"),
                (preparing, effects.SUBMISSION_PACKAGE, "exhaust_github_failures",
                 "submission_comment_failed")):
            for status in (effects.FAILED, effects.STALE):
                rec = make()
                with self.subTest(effect=effect, status=status):
                    for count in range(1, LIMIT):
                        result = tick(rec, outcome(rec, effect, status, reason="why"),
                                      evidence=rewrite())
                        self.assertEqual(kinds(result), [])
                        [rec] = staged(result, "contributions")
                        self.assertEqual((rec["budget"]["github_failures"]["count"],
                                          result.report["effects"][0]["github_failures"],
                                          result.report["effects"][0]["folded"]),
                                         (count, count, True))
                    result = tick(rec, outcome(rec, effect, status, reason="why"),
                                  evidence=rewrite())
                    self.assertEqual(kinds(result), [verb])
                    wait = final(result, rec)
                    self.assertEqual((engine.state_key(wait),
                                      wait["pending_human_action"]["kind"],
                                      wait["pending_human_action"]["counter"]),
                                     ("handoff.waiting_human", pending, "github_failures"))
                    # The one verb records what kept failing.
                    event = staged(result, "events")[-1]
                    self.assertEqual((event["details"]["pending_human_action"],
                                      event["details"]["github_failures"]), (pending, LIMIT))

    def test_an_expired_rewrite_leads_back_to_a_fresh_one(self):
        rec = building()
        old = rewrite((T - timedelta(days=handoff.artifact_retention_days())).isoformat())
        result = tick(rec, evidence=old)
        self.assertEqual(kinds(result)[0], "expire_submission_rewrite")
        expired = staged(result, "contributions")[0]
        self.assertEqual((engine.state_key(expired), lifecycle.submission_step(expired),
                          expired["submission_rewrite_id"]),
                         ("handoff.preparing", lifecycle.STEP_REWRITE, None))
        # A rewrite that is still available keeps the state.
        self.assertEqual(kinds(tick(rec, evidence=rewrite())), [])

    def test_every_effect_row_and_exhaustion_is_a_row_of_the_table(self):
        verbs = {e.verb for e in lifecycle.table_edges()}
        self.assertEqual(set(controller.EFFECT_ROWS) - verbs, set())
        self.assertEqual(set(controller.EFFECT_EXHAUSTIONS) - verbs, set())
        for verb in controller.EFFECT_EXHAUSTIONS:
            edges = [e for e in lifecycle.table_edges() if e.verb == verb]
            self.assertTrue(all("github_failures" in e.transition.exhausts for e in edges), verb)


# --------------------------------------------------------------------------
# Nothing is durable between two passes


class TestNoOperationRecord(unittest.TestCase):
    """An effect leaves no record of its own: what it did is read from the
    remote again, and `.state/operations/` is no state."""

    def test_operations_is_no_state_kind(self):
        from pipeline import common, state

        self.assertNotIn("operations", common.STATE_KINDS)
        self.assertEqual(set(common.STATE_KINDS),
                         {"contributions", "commands", "events", "evidence"})
        path = ".state/operations/op-020bafef652385afa2495733.json"
        self.assertEqual(state.check_blob(path, b"{}", OPEN),
                         [f"{path}: not under an allowed .state/<kind>/ directory"])
        for kind in ("operations", "receipts", "tokens"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as directory:
                store = state.StateStore(Path(directory), OPEN)
                with self.assertRaises(KeyError):
                    store.stage(kind, {"operation_id": "op-1"})
                self.assertFalse((Path(directory) / ".state" / kind).exists())

    def test_a_commit_that_writes_an_operation_is_refused(self):
        from pipeline import state
        from tests.helpers import git

        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            git(repo, "init", "-q")
            (repo / "README").write_text("x")
            git(repo, "add", "-A")
            git(repo, "commit", "-qm", "base")
            base = git(repo, "rev-parse", "HEAD")
            path = repo / ".state/operations/op-020bafef652385afa2495733.json"
            path.parent.mkdir(parents=True)
            path.write_text("{}")
            git(repo, "add", "-A")
            git(repo, "commit", "-qm", "candidate")
            report = state.validate_state_diff(repo, base, "HEAD", OPEN)
        self.assertTrue(any("not under an allowed" in problem for problem in report.problems),
                        report.problems)

    def test_the_tick_stages_no_other_kind_than_the_state_has(self):
        from pipeline import common

        rec = unpublished()
        for out in (pr_outcome(rec), failed(rec, effects.DEVELOPMENT_PR), None):
            result = tick(rec, out)
            self.assertLessEqual({kind for kind, _record in result.staged},
                                 set(common.STATE_KINDS))
        self.assertNotIn("dev_pr_requests", tick(rec).report)
        self.assertNotIn("handoff_requests", tick(rec).report)

    def test_a_record_keeps_no_reference_to_an_operation(self):
        rec = unpublished()
        self.assertNotIn("active_operation_id", rec)
        old = dict(rec, active_operation_id="op-020bafef652385afa2495733")
        with self.assertRaises(schemas.SchemaError):
            schemas.validate("contribution", old)

    def test_an_event_that_names_a_counter_of_the_operations_is_read_as_failed_calls(self):
        self.assertEqual({name: lifecycle.current_counter(name) for name in
                          ("operation_launch", "upstream_branch", "submission_comment")},
                         dict.fromkeys(("operation_launch", "upstream_branch",
                                        "submission_comment"), "github_failures"))

    def test_no_command_resolves_an_operation(self):
        from pipeline import commands

        with self.assertRaisesRegex(commands.CommandError, "unknown command"):
            commands.parse("/upstreaming resolve-operation operation=op-"
                           "020bafef652385afa2495733 disposition=failed reason=x")

    def test_the_operation_machinery_is_gone(self):
        import importlib.util

        root = Path(__file__).resolve().parents[1]
        for module in ("recovery", "fork_writer"):
            self.assertIsNone(importlib.util.find_spec(module), module)
        for path in ("schemas/operation.schema.json", "scripts/collect_receipts.sh",
                     ".github/workflows/dev-pr.yml", ".github/workflows/handoff.yml"):
            self.assertFalse((root / path).exists(), path)
        for name in ("OPERATIONS", "QUIESCENT"):
            self.assertFalse(hasattr(lifecycle, name), name)
        self.assertFalse(hasattr(lifecycle.Trigger, "OPERATION"))
        guards = {guard for edge in lifecycle.table_edges() for guard in edge.transition.guard
                  if isinstance(guard, str)}
        self.assertFalse({g for g in guards if "no open operation" in g})


# --------------------------------------------------------------------------
# The pass of the tick (``reconcile``)

TRUSTED = {"GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": CONTROL_REPO,
           "GITHUB_REF": "refs/heads/main", "GITHUB_RUN_ID": "77"}
APP = {"RISEPROJECT_UPSTREAMING_APP_CLIENT_ID": "client",
       "RISEPROJECT_UPSTREAMING_APP_PRIVATE_KEY": "key"}
# Tokens a pass must never take in place of an App token.
OTHER_TOKENS = {"GITHUB_TOKEN": "workflow", "GH_TOKEN": "read"}


class TestEffectsPass(unittest.TestCase):
    def test_the_effects_are_made_with_the_minter_and_the_issue_token_of_the_tick(self):
        rec, made = unpublished(), {unpublished()["contribution_id"]: {"status": "confirmed"}}
        mint, reader = Mint(), Reader()
        with mock.patch.dict(os.environ, dict(TRUSTED, **OTHER_TOKENS), clear=True), \
                mock.patch.object(effects, "run", return_value=made) as run:
            self.assertEqual(remote_effects(reader, [rec], OPEN, mint, now=T,
                                            evidence=rewrite()), ({}, made))
        args, kwargs = run.call_args
        self.assertEqual(args, (reader, [rec], rewrite(), OPEN, mint))
        self.assertEqual(kwargs["now"], T)
        # The package is posted with the issue token the workflow minted.
        self.assertIsInstance(kwargs["issue_api"], status_ledger.Api)
        self.assertEqual(kwargs["issue_api"].token, "issue-token")
        self.assertEqual(mint.calls, [])

    def test_what_a_dry_run_stopped_is_not_folded(self):
        rec = unpublished()
        made = {rec["contribution_id"]: {"status": effects.DRY_RUN}}
        with mock.patch.object(effects, "run", return_value=made):
            self.assertEqual(remote_effects(Reader(), [rec], OPEN, Mint()), ({}, {}))

    def test_a_read_that_finds_an_effect_due_is_answered_by_the_status(self):
        """Only such a read: what decides a write is read again."""
        rec, live, status = unpublished(), object(), object()
        for effect, reader in ((effects.DEVELOPMENT_PR, status), (effects.CI_RERUN, live),
                               (effects.UPSTREAM_BRANCH, live)):
            with self.subTest(effect=effect), \
                    mock.patch.object(effects, "due", return_value=effect), \
                    mock.patch.object(effects, "run_one", return_value={"status": "x"}) as one:
                effects.run(live, [rec], {}, OPEN, Mint(), now=T, status=status)
                self.assertIs(one.call_args.kwargs["reader"], reader)

    def test_the_minter_mints_from_the_fork_organization_app_and_clears_its_key(self):
        minted = []

        def mint(client_id, private_key, owner, *, permissions, repositories=None):
            minted.append((client_id, private_key, owner, permissions, repositories))
            return "minted"

        with mock.patch.dict(os.environ, dict(TRUSTED, **APP, **OTHER_TOKENS), clear=True), \
                mock.patch.object(app_token, "mint", mint):
            fork_mint = tokens.fork_minter()
            # The App's key leaves the environment before anything else runs.
            self.assertFalse(set(APP) & set(os.environ))
            self.assertEqual(minted, [])
            self.assertEqual(fork_mint(effects.FORK_PERMISSIONS, ["proj"]), "minted")
        from pipeline.common import FORK_ORG
        self.assertEqual(minted, [("client", "key", FORK_ORG, effects.FORK_PERMISSIONS,
                                   ["proj"])])

    def test_the_pass_reads_no_workflow_token(self):
        root = Path(__file__).resolve().parents[1]
        for name in ("pipeline/effects.py", "pipeline/dev_pr.py", "pipeline/app_token.py"):
            source = (root / name).read_text()
            for token in ("GITHUB_TOKEN", "GH_TOKEN", "github.token"):
                self.assertNotIn(token, source, name)


class TestFailedMintOfAnEffect(unittest.TestCase):
    """A fork token that cannot be minted fails the effect of its
    contribution: the mint is tried once, the workflow token is never used
    instead, and the run goes on."""

    def effects_pass(self, env, *records):
        stderr = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(dev_pr, "Api", side_effect=self.fail), \
                contextlib.redirect_stderr(stderr):
            mint = tokens.fork_minter()
            left = dict(os.environ)
            return (remote_effects(Reader(), records, OPEN, mint, now=T)[1], stderr.getvalue(),
                    left)

    def test_missing_credentials_fail_the_effect_and_no_other_token_is_taken(self):
        # No App credentials: the development PR that is due cannot get its
        # fork token, and neither workflow token is taken in its place.
        rec = unpublished()
        out, stderr, left = self.effects_pass(dict(TRUSTED, **OTHER_TOKENS), rec)
        outcome = out[rec["contribution_id"]]
        self.assertEqual((outcome["effect"], outcome["status"]),
                         (effects.DEVELOPMENT_PR, effects.FAILED))
        self.assertIn("not set", outcome["reason"])
        [line] = [line for line in stderr.splitlines() if line.startswith("::error ")]
        self.assertTrue(line.startswith("::error title=App token::"), line)
        self.assertIn("the workflow token is never used in its place", line)
        # The credentials of the fork organization's App left the environment.
        self.assertFalse(set(APP) & set(left))

    def test_a_refused_mint_is_tried_once_for_each_contribution(self):
        calls = []

        def refuse(client_id, private_key, owner, *, permissions, repositories=None):
            calls.append((permissions, repositories))
            raise app_token.MintError("the App has no installation on the organization")

        other = dict(unpublished(), contribution_id="example--other/2")
        with mock.patch.object(app_token, "mint", refuse):
            out, stderr, _left = self.effects_pass(dict(TRUSTED, **APP),
                                                   unpublished(), other)
        self.assertEqual({o["status"] for o in out.values()}, {effects.FAILED})
        self.assertEqual(len(out), 2)
        self.assertIn("no installation", stderr)
        self.assertEqual(calls, [(effects.FORK_PERMISSIONS, ["proj"])] * 2)

    def test_nothing_due_needs_no_token_and_no_credentials(self):
        """The run of a state with no effect due mints nothing, so missing
        App credentials do not fail it."""
        with mock.patch.dict(os.environ, TRUSTED, clear=True), \
                mock.patch.object(app_token, "mint", side_effect=self.fail):
            mint = tokens.fork_minter()
            self.assertEqual(remote_effects(Reader(), [contribution()], OPEN, mint, now=T),
                             ({}, {}))


class TestWorkflowsToDisable(PassCase):
    """A fork workflow that must not run and that GitHub registers late is
    disabled by the pass that first reads it as registered."""

    PATHS = [".github/workflows/a.yml", ".github/workflows/b.yml"]

    def waiting(self, **over):
        return contribution("planning", activity="idle", workflows_to_disable=self.PATHS, **over)

    def test_it_is_disabled_and_taken_off_the_list_once_registered(self):
        rec = self.waiting()
        with mock.patch.object(provisioning, "registered_to_disable",
                               return_value=([self.PATHS[0]], [])), \
                mock.patch.object(provisioning, "disable_workflows",
                                  return_value=[self.PATHS[0]]) as disable:
            outcomes = self.run_pass(rec)
        self.assertEqual(disable.call_args.args[1:], (FORK, [self.PATHS[0]]))
        self.assert_one_mint_for_the_fork()
        result = tick(rec, outcomes[rec["contribution_id"]])
        self.assertEqual({tuple(r["workflows_to_disable"])
                          for r in staged(result, "contributions")}, {(self.PATHS[1],)})
        self.assertEqual(result.report["effects"][0]["verb"], "workflows_to_disable_recorded")

    def test_an_already_inactive_one_needs_no_token(self):
        rec = self.waiting()
        with mock.patch.object(provisioning, "registered_to_disable",
                               return_value=([], list(self.PATHS))):
            outcomes = self.run_pass(rec)
        self.assertEqual(self.mint.calls, [])
        result = tick(rec, outcomes[rec["contribution_id"]])
        self.assertIsNone(staged(result, "contributions")[-1]["workflows_to_disable"])

    def test_nothing_is_done_while_unregistered_paused_or_closed(self):
        self.assertEqual((self.run_pass(self.waiting()), self.mint.calls), ({}, []))
        self.assertFalse(effects.disable_due(self.waiting(paused=True), OPEN))
        self.assertFalse(effects.disable_due(dict(self.waiting(), phase="closed"), OPEN))
        self.assertFalse(effects.disable_due(self.waiting(), policy(read_only=True)))
        self.assertFalse(effects.disable_due(contribution(), OPEN))

    def test_a_failure_keeps_the_list_and_alerts(self):
        rec = self.waiting()
        result = tick(rec, failed(rec, effects.DISABLE_WORKFLOWS))
        self.assertFalse(result.report["effects"][0]["folded"])
        self.assertTrue(any("could not be disabled" in a["alert"]
                            for a in result.report["alerts"]))
        self.assertTrue(all(r["workflows_to_disable"] == self.PATHS
                            for r in staged(result, "contributions")))


if __name__ == "__main__":
    unittest.main()
