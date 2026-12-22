# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Development on the table's rows.

The Result of a patch task is folded by the rows of
``development.agent_running``; the published head is observed by the rows of
``development.waiting_ci`` only; a requested task is recovered by the dispatch
and task recovery rows; a held publication waits for its retries in
``development.agent_running``.
"""

from __future__ import annotations

import contextlib
import copy
import io
import unittest
from datetime import datetime, timedelta
from unittest import mock

from pipeline import (
    ci_evidence,
    ci_logs,
    collect,
    commands,
    common,
    effects,
    engine,
    lifecycle,
    observe_ci,
    schemas,
    task_history,
)
from pipeline import (
    tick as tick_module,
)
from pipeline.steps import decide as controller
from scripts import ci_rerun
from tests import helpers, test_ci_rerun
from tests.helpers import (
    NOW,
    OWNER,
    SHA_A,
    SHA_B,
    apply_command,
    ci_record,
    contribution,
    policy,
    runner_loss,
    take,
)
from tests.test_late_results import WORK, ci_snapshot, publication

T = datetime.fromisoformat("2026-11-23T09:00:00+00:00")
POLICY = policy()
PATH = ".state/contributions/example--proj--12.json"
REVIEW = {"review_ids": [77], "comment_ids": [], "conversation_comment_ids": [],
          "reviews": [{"id": 77, "body": "Please keep the aarch64 row."}], "comments": [],
          "conversation_comments": [], "inquiry_comment_ids": [],
          "inquiry_conversation_comment_ids": [], "inquiry_comments": [],
          "inquiry_conversation_comments": []}
FROZEN_ISSUE = {"id": 5000, "number": 12, "description": "d", "description_digest": "d" * 64,
                "url": "https://github.com/riseproject-dev/porting-agent/issues/12"}


def record(activity="waiting_ci", **fields):
    return contribution(activity=activity, plan_evidence_id="plan-1", scope_paths=["a"],
                        scope_coverage_complete=True, **fields)


def running(**fields):
    fields.setdefault("active_task", dict(WORK))
    return record("agent_running", **fields)


def tick(rec, publications=(), *, observe=True, verdict="pending", head=SHA_A, feedback=None,
         now=T, evidence=None, runs=(), queue=None, pull=None, ci=None,
         lost=(), cancels=None, api=None, effect_outcomes=None, provision=None):
    snapshot = tick_module.Snapshot({"c": copy.deepcopy(rec)}, {}, dict(evidence or {}))
    # ``queue`` names, by task id, the tasks whose run completed (`completed`)
    # without a Result; without it or ``runs`` the runs are not listed.
    task_runs, readings = None, {}
    work = (rec.get("active_task") or {})
    if work.get("dedupe_key") in (queue or {}) and not work.get("launched_at"):
        # A task whose run ended was launched.
        rec = dict(rec, active_task=dict(work, launched_at=work["requested_at"]))
        snapshot.contributions["c"] = copy.deepcopy(rec)
    if runs or queue is not None:
        task_runs = [r for r in runs if "name" in r]
        for key, state in (queue or {}).items():
            if state == "completed":
                task_runs.append({"id": "4242", "name": key, "status": "completed",
                                  "conclusion": "success", "workflow": "worker.lock.yml",
                                  "created_at": "2026-01-01T00:00:00Z"})
                readings[key] = {"result": helpers.result_missing(key)[key], "failure": None}

    def review_feedback(_api, _record, _authority, check_pull=False):
        if check_pull and pull:
            return {"pr_mismatch": pull}
        return copy.deepcopy(feedback)

    with mock.patch("pipeline.observe_ci.collect.branch_head", return_value={"head": head}), \
            mock.patch("pipeline.observe_ci.collect.development_review_feedback",
                       side_effect=review_feedback), \
            mock.patch("pipeline.observe_ci.collect.ci_snapshot",
                       return_value=ci or ci_snapshot(head, verdict)), \
            mock.patch("pipeline.observe_ci.collect.classify_interruptions", side_effect=runner_loss(lost, cancels)), \
            mock.patch("pipeline.tick.read_provision",
                       side_effect=lambda _api, outcome, _record: outcome), \
            contextlib.redirect_stderr(io.StringIO()):
        return tick_module.tick(api or (helpers.NoReadApi() if observe else None), snapshot,
                              policy=POLICY, now=now, publications=list(publications), observe=observe,
                              task_runs=task_runs, run_readings=readings,
                              effect_outcomes=effect_outcomes, provision=helpers.provisions(provision))


def final(output, rec):
    staged = [r for kind, r in output.staged if kind == "contributions"]
    return staged[-1] if staged else rec


def kinds(output):
    return [e["kind"] for kind, e in output.staged if kind == "events"]


def rerun_outcome(rec, status="rerun", runs=((777, 1, 2),)):
    """The outcome of a `no_change` Result whose worker run reran the failed
    jobs (``ci_rerun.publish``): ``rerun`` with the attempts it read back on
    the head, or ``superseded`` or ``nothing_to_rerun`` without a run."""
    out = dict(publication(rec, "no_change"), stage="ci_rerun",
               rerun={"status": status, "runs": [], "head_sha": rec["fork"]["head_sha"]})
    if status == "rerun":
        out["rerun"]["runs"] = [{"run_id": r, "from_attempt": f, "run_attempt": a}
                                for r, f, a in runs]
    return out


def pushed(rec, check="accepted", *, head=SHA_B, branch=SHA_B, files=("b",), **fields):
    """The outcome of a worker run that pushed ``head`` over the recorded
    head, with the branch head the tick read (``branch``) and the verdict of
    the checks made after the push."""
    out = dict(publication(rec, "pushed"), head=head, branch_head=branch,
               check={"status": check} if check == "accepted"
               else {"status": "rejected", "stage": "review_loop", "reason": check},
               changed_files=list(files), **fields)
    out["task"] = dict(out["task"], expected_head=rec["fork"]["head_sha"])
    return out


class TestPatchResults(unittest.TestCase):
    """Every Result of a patch task takes a row of `development.agent_running`."""

    def test_each_result_takes_its_row(self):
        expected = {
            "pushed": ("record_pushed_patch", "development.waiting_ci", False),
            # A pushed head that failed a check made after the push.
            "pushed_rejected": ("reject_pushed_patch", "development.fix_needed", True),
            # A push that did not land leaves the task without a usable
            # Result: a fresh graph.
            "push_failed": ("allocate_task_retry", "development.agent_running", True),
            "uncertain": ("allocate_task_retry", "development.agent_running", True),
            "proposal": ("reject_patch_proposal", "development.fix_needed", True),
            # A `no_change` report without the receipt of the rerun is not
            # usable either; with it, see the next test.
            "no_change": ("allocate_task_retry", "development.agent_running", True),
            "rejected_validation": ("reject_patch_proposal", "development.fix_needed", True),
            "worker_blocked": ("reject_patch_proposal", "development.fix_needed", True),
            "rejected_stale": ("discard_stale_patch", "development.fix_needed", True),
            "infra_error": ("allocate_task_retry", "development.agent_running", True),
        }
        for name, (verb, target, bumped) in expected.items():
            with self.subTest(result=name):
                rec = running()
                result = (pushed(rec) if name == "pushed"
                          else pushed(rec, "P0 open") if name == "pushed_rejected"
                          else dict(publication(rec, name)))
                new, staged = tick_module.apply_publication(
                    rec, result, now=NOW, policy=POLICY, worker_run_id="555")
                events = [e for kind, e in staged if kind == "events"]
                self.assertEqual([e["kind"] for e in events], [verb])
                self.assertEqual(engine.state_key(new), target)
                self.assertEqual(events[0]["revision_bumped"], bumped)
                self.assertEqual(new["active_task"] is None, verb != "allocate_task_retry")
                self.assertIsNone(engine.state_problem(new))
                charged = events[0]["details"].get("charged", [])
                # Every task that ends is counted until tests pass on a head;
                # a patch that no longer applies to the branch is not.
                self.assertEqual("failed_tasks" in charged, verb != "discard_stale_patch")
                self.assertEqual(new["budget"]["failed_tasks"],
                                 rec["budget"]["failed_tasks"]
                                 + (verb != "discard_stale_patch"))
                self.assertEqual("test_reruns" in charged, verb == "request_ci_rerun")
        # A blocked Result records its rehearsal evidence and names it in the
        # event; no row records it as pending feedback.
        rec = running()
        new, staged = tick_module.apply_publication(
            rec, dict(publication(rec, "worker_blocked")), now=NOW, policy=POLICY,
            worker_run_id="555")
        evidence = [e for kind, e in staged if kind == "evidence"]
        self.assertEqual([e["kind"] for e in evidence], ["rehearsal", "worker_report"])
        self.assertEqual(evidence[1]["data"]["rehearsal_evidence_id"], evidence[0]["evidence_id"])
        self.assertEqual([e["details"]["evidence_id"] for kind, e in staged if kind == "events"],
                         [evidence[0]["evidence_id"]])
        self.assertEqual(new.get("pending_feedback_evidence_ids") or [], [])

    def test_a_no_change_report_reruns_ci_within_test_reruns_without_feedback(self):
        """The repair worker classifies: a `no_change` Result reports a failure
        not caused by the patch. Without carried feedback and within
        `test_reruns` it takes `request_ci_rerun`; CI on the head is read
        again in `development.waiting_ci`. With carried feedback, or once
        `test_reruns` is spent for the head, it counts as
        `reject_patch_proposal`."""
        rec = running(last_ci_evidence_id="ci-0")
        new, staged = tick_module.apply_publication(
            rec, rerun_outcome(rec), now=NOW, policy=POLICY, worker_run_id="555")
        events = [e for kind, e in staged if kind == "events"]
        self.assertEqual([e["kind"] for e in events], ["request_ci_rerun"])
        self.assertEqual(events[0]["details"]["rerun"]["status"], "rerun")
        self.assertEqual(events[0]["details"]["rerun"]["runs"],
                         [{"run_id": 777, "from_attempt": 1, "run_attempt": 2}])
        # The attempts read back are recorded on the record: nothing is left
        # to request, and a snapshot of an older attempt decides nothing.
        self.assertEqual(new["ci_rerun"], {"head_sha": SHA_A, "evidence_id": None, "runs": [
            {"run_id": 777, "from_attempt": 1, "run_attempt": 2}]})
        self.assertIsNone(ci_rerun.pending(new))
        self.assertTrue(ci_rerun.awaited(new, SHA_A, {777: 1}))
        self.assertFalse(ci_rerun.awaited(new, SHA_A, {777: 2}))
        self.assertEqual((engine.state_key(new), new["revision"], new["last_ci_evidence_id"],
                          new["active_task"], new["pending_human_action"]),
                         ("development.waiting_ci", rec["revision"], None, None, None))
        self.assertEqual(new["budget"]["reruns"], {"head_sha": SHA_A, "count": 1})
        # The task did not end in a head whose tests pass: it is counted.
        self.assertEqual(sorted(events[0]["details"]["charged"]), ["failed_tasks", "test_reruns"])
        self.assertEqual(new["budget"]["failed_tasks"], rec["budget"]["failed_tasks"] + 1)
        # The attempt before the rerun decides nothing; the new attempt
        # nominates when it passes and is a failure again when it fails.
        self.assertEqual(kinds(tick(new, verdict="passed")), [])
        self.assertEqual(kinds(attempt_tick(new, 2, "passed")), ["nominate_for_handoff"])
        self.assertEqual(kinds(attempt_tick(new, 2, "failed"))[:1], ["record_ci_failure"])
        # `test_reruns` is spent for this head: the next report is rejected.
        spent = lifecycle.budget_limit("test_reruns", POLICY)
        again = dict(running(), budget=dict(
            new["budget"], reruns={"head_sha": SHA_A, "count": spent}))
        rejected, staged = tick_module.apply_publication(
            again, rerun_outcome(again), now=NOW, policy=POLICY, worker_run_id="555")
        self.assertEqual([e["kind"] for kind, e in staged if kind == "events"],
                         ["reject_patch_proposal"])
        self.assertEqual(engine.state_key(rejected), "development.fix_needed")
        self.assertEqual(rejected["budget"]["failed_tasks"],
                         again["budget"]["failed_tasks"] + 1)
        # The reason ids of the task are not feedback: it takes the rerun.
        reasons = running(last_ci_evidence_id="ci-0")
        reasons["active_task"]["reason_ids"] = ["ci-0", "review-0"]
        _new, staged = tick_module.apply_publication(
            reasons, rerun_outcome(reasons), now=NOW, policy=POLICY, worker_run_id="555")
        self.assertEqual([e["kind"] for kind, e in staged if kind == "events"],
                         ["request_ci_rerun"])
        # A task that carries feedback never takes the rerun.
        carried = running(pending_feedback_evidence_ids=["review-1"])
        carried["active_task"]["feedback_evidence_ids"] = ["review-1"]
        rejected, staged = tick_module.apply_publication(
            carried, rerun_outcome(carried), now=NOW, policy=POLICY, worker_run_id="555")
        self.assertEqual([e["kind"] for kind, e in staged if kind == "events"],
                         ["reject_patch_proposal"])
        self.assertEqual(rejected["pending_feedback_evidence_ids"], ["review-1"])

    def test_a_no_change_result_of_patch_task_is_published_by_the_rerun(self):
        """A `development_patch` task (requested without pending feedback) may
        take `request_ci_rerun` like a repair task: the trusted publication job
        admits its `no_change` Result (`ci_rerun.preflight`), and the
        reconciler folds the receipt by the row, never as a failed
        publication."""
        work = dict(WORK, task="development_patch",
                    dedupe_key=WORK["dedupe_key"].replace("development_repair",
                                                          "development_patch"))
        rec = running(active_task=work, last_ci_evidence_id="ci-0")
        record_ = copy.deepcopy(rec)
        record_["active_task"] = dict(test_ci_rerun.WORK, task="development_patch")
        pre = ci_rerun.preflight(
            record=record_, task=test_ci_rerun.task(task="development_patch"),
            proposal=test_ci_rerun.no_change_proposal(record_), policy=POLICY, now=NOW,
            fork_lookup=lambda _n: {"id": 2, "full_name": rec["fork"]["name"]})
        self.assertEqual(pre, {"rerun": True, "fork_name": "proj", "reason": None})
        for status in ("nothing_to_rerun", "rerun"):
            with self.subTest(receipt=status):
                new, staged = tick_module.apply_publication(
                    rec, rerun_outcome(rec, status), now=NOW, policy=POLICY,
                    worker_run_id="555")
                self.assertEqual([e["kind"] for kind, e in staged if kind == "events"],
                                 ["request_ci_rerun"])
                self.assertEqual(engine.state_key(new), "development.waiting_ci")
                self.assertIsNone(engine.state_problem(new))
                self.assertEqual(kinds(attempt_tick(new, 2, "passed")),
                                 ["nominate_for_handoff"])

    def test_an_accepted_push_clears_exactly_the_feedback_its_task_carried(self):
        rec = running(pending_feedback_evidence_ids=["review-1", "review-2"])
        rec["active_task"]["feedback_evidence_ids"] = ["review-1"]
        new, staged = tick_module.apply_publication(
            rec, pushed(rec), now=NOW, policy=POLICY, worker_run_id="555")
        self.assertEqual(new["pending_feedback_evidence_ids"], ["review-2"])
        self.assertEqual(new["scope_paths"], ["a", "b"])
        self.assertEqual(new["budget"]["reruns"],
                         {"head_sha": SHA_A, "count": 0})
        # Feedback recorded after the allocation stays pending: no nomination,
        # a task carrying it is due again and requested in the same tick.
        out = tick(new, verdict="passed")
        self.assertEqual(kinds(out), ["return_for_feedback", "request_patch"])
        after = final(out, new)
        self.assertEqual(engine.state_key(after), "development.agent_running")
        self.assertEqual(after["active_task"]["feedback_evidence_ids"], ["review-2"])
        self.assertNotIn("handoff_deferred", out.report["observation"][0])
        # Without it, passing CI nominates.
        cleared = dict(new, pending_feedback_evidence_ids=[])
        out = tick(cleared, verdict="passed")
        self.assertEqual(kinds(out), ["nominate_for_handoff"])

    def test_only_pushed_files_outside_the_scope_join_it(self):
        """An accepted pushed patch adds to `scope_paths` only the files no admitted
        path matches; an extension that would leave the scope invalid is
        named in the event and not recorded, and the Result is folded."""
        scope = ["cmd/widget/*", "pkg/qemu/*", "Makefile", "go.mod"] + [
            f"pkg/part{i}/*" for i in range(26)]
        self.assertEqual(len(scope), 30)

        def fold(rec, files, verb="record_pushed_patch"):
            result = pushed(rec, files=files)
            new, staged = tick_module.apply_publication(rec, result, now=NOW, policy=POLICY,
                                                      worker_run_id="555")
            [event] = [e for kind, e in staged if kind == "events"]
            self.assertEqual(event["kind"], verb)
            schemas.validate("contribution", new)
            return new, event

        rec = dict(running(), scope_paths=list(scope))
        new, event = fold(rec, ["cmd/widget/main.go", "pkg/qemu/run.go", "Makefile",
                                "pkg/part3/x.go"])
        self.assertEqual(new["scope_paths"], scope)
        self.assertNotIn("scope_extension", event["details"])
        new, event = fold(rec, ["cmd/widget/main.go", "docs/riscv64.md", "docs/riscv64.md"])
        self.assertEqual(new["scope_paths"], scope + ["docs/riscv64.md"])
        self.assertEqual(event["details"]["scope_extension"], ["docs/riscv64.md"])
        full = scope + [f"pkg/more{i}/*" for i in range(common.SCOPE_PATHS_MAX - len(scope))]
        new, event = fold(dict(rec, scope_paths=full), ["a1", "a2", "a3"])
        self.assertEqual(new["scope_paths"], full)
        self.assertIn("did not join the scope", event["details"]["scope_extension_not_recorded"])
        self.assertEqual(engine.state_key(new), "development.waiting_ci")


class TestPushedResults(unittest.TestCase):
    """The worker run pushes its own commits; the controller accepts the
    Result by reading the branch head and comparing it with the head the
    Result names."""

    def test_the_tick_reads_the_branch_and_compares(self):
        rec = running()
        result = pushed(rec, branch=None)
        result.pop("branch_head")
        # The branch is at the pushed head: the Result is accepted.
        out = tick(rec, [result], head=SHA_B, observe=False)
        self.assertEqual(kinds(out), ["record_pushed_patch"])
        # The branch is still at the head the task started from: the push did
        # not land, and a fresh graph is allocated.
        out = tick(rec, [result], head=rec["fork"]["head_sha"], observe=False)
        self.assertEqual(kinds(out), ["allocate_task_retry"])
        self.assertEqual(final(out, rec)["active_task"]["attempt"], 2)
        # The branch moved elsewhere: the proposal no longer applies.
        out = tick(rec, [result], head="e" * 40, observe=False)
        self.assertEqual(kinds(out)[:1], ["discard_stale_patch"])

    def test_a_failed_push_is_decided_by_the_branch(self):
        """What the push job reports about a failed push proves nothing
        about the branch: the controller reads it."""
        rec = running()
        result = dict(pushed(rec), status="push_failed", failure_class="infrastructure",
                      reason="the branch could not be read back: HTTP 502")
        del result["branch_head"], result["check"]
        # The push landed: the head is recorded and the repair starts from it.
        out = tick(rec, [result], head=SHA_B, observe=False)
        self.assertEqual(kinds(out)[0], "reject_pushed_patch")
        event = [e for kind, e in out.staged if kind == "events"][0]
        self.assertEqual(event["details"]["check_stage"], "check")
        self.assertIn("did not run", event["details"]["check_reason"])
        self.assertEqual(final(out, rec)["fork"]["head_sha"], SHA_B)
        # The push did not land: a fresh task.
        out = tick(rec, [result], head=rec["fork"]["head_sha"], observe=False)
        self.assertEqual(kinds(out), ["allocate_task_retry"])
        # The branch moved elsewhere: the proposal no longer applies.
        out = tick(rec, [result], head="e" * 40, observe=False)
        self.assertEqual(kinds(out)[:1], ["discard_stale_patch"])
        # A branch that cannot be read decides nothing.
        with mock.patch("pipeline.tick.collect.branch_head",
                        side_effect=collect.CollectError("HTTP 502")):
            snapshot = tick_module.Snapshot({"c": copy.deepcopy(rec)}, {}, {})
            with contextlib.redirect_stderr(io.StringIO()):
                out = tick_module.tick(None, snapshot, policy=POLICY, now=T,
                                     publications=[result], observe=False)
        self.assertEqual(kinds(out), [])

    def test_a_branch_that_cannot_be_read_defers_the_fold(self):
        rec = running()
        result = pushed(rec)
        result.pop("branch_head")
        with mock.patch("pipeline.tick.collect.branch_head",
                        side_effect=collect.CollectError("HTTP 502")):
            snapshot = tick_module.Snapshot({"c": copy.deepcopy(rec)}, {}, {})
            with contextlib.redirect_stderr(io.StringIO()):
                out = tick_module.tick(None, snapshot, policy=POLICY, now=T,
                                     publications=[result], observe=False)
        self.assertEqual(kinds(out), [])
        self.assertIn("could not be read", out.report["publications"][0]["deferred"])

    def test_a_rejected_push_records_the_head_and_the_repair_starts_from_it(self):
        rec = running(pending_feedback_evidence_ids=["review-1"])
        rec["active_task"]["feedback_evidence_ids"] = ["review-1"]
        new, staged = tick_module.apply_publication(
            rec, pushed(rec, "the review loop left a P0 finding open"), now=NOW,
            policy=POLICY, worker_run_id="555")
        [event] = [e for kind, e in staged if kind == "events"]
        self.assertEqual(event["kind"], "reject_pushed_patch")
        self.assertEqual((event["details"]["check_stage"], event["details"]["head"]),
                         ("review_loop", SHA_B))
        self.assertIn("P0", event["details"]["check_reason"])
        self.assertEqual((engine.state_key(new), new["fork"]["head_sha"],
                          new["pending_feedback_evidence_ids"], new["budget"]["reruns"]),
                         ("development.fix_needed", SHA_B, ["review-1"],
                          {"head_sha": SHA_B, "count": 0}))
        self.assertEqual(new["budget"]["failed_tasks"],
                         rec["budget"]["failed_tasks"] + 1)
        # The pushed files never join the scope of a rejected push.
        self.assertEqual(new["scope_paths"], rec["scope_paths"])
        # The head is recorded, so the observation sees no human push.
        out = tick(new, head=SHA_B)
        self.assertNotIn("record_head_change", kinds(out))

    def test_a_confirmed_publication_of_an_earlier_pipeline_is_a_pushed_head(self):
        rec = running()
        legacy = dict(publication(rec, "published"), candidate=SHA_B, branch_head=SHA_B,
                      operation={"operation_id": "op-1", "proposed": {"changed_files": ["b"]}})
        new, staged = tick_module.apply_publication(rec, legacy, now=NOW, policy=POLICY,
                                                  worker_run_id="555")
        self.assertEqual([e["kind"] for kind, e in staged if kind == "events"],
                         ["record_pushed_patch"])
        self.assertEqual(new["scope_paths"], ["a", "b"])


class TestObservation(unittest.TestCase):
    """`development.waiting_ci` is observed by its rows; `development.fix_needed`
    only for a moved head and for review feedback on the recorded head."""

    def test_a_head_that_moved_while_task_ran_is_recorded_after_the_stale_result(self):
        rec = running()
        self.assertNotEqual(rec["fork"]["head_sha"], SHA_B)
        stale = publication(rec, "rejected_stale")
        # The stale Result is folded first (`discard_stale_patch`, nothing
        # charged); the observation of the same tick then records the head in
        # `development.fix_needed` before any task is requested.
        out = tick(rec, [stale], head=SHA_B)
        self.assertEqual(kinds(out), ["discard_stale_patch", "record_head_change"])
        self.assertEqual(out.report["requested_effects"], [])
        after = final(out, rec)
        self.assertEqual(engine.state_key(after), "development.waiting_ci")
        self.assertEqual(after["fork"]["head_sha"], SHA_B)
        self.assertEqual(after["budget"]["attempts_used"], rec["budget"]["attempts_used"])
        self.assertEqual(after["budget"]["failed_tasks"], rec["budget"]["failed_tasks"])
        # The next tick waits for CI on the recorded head.
        later = tick(after, head=SHA_B)
        self.assertEqual(later.report["requested_effects"], [])

    def test_a_review_while_task_is_due_is_carried_by_the_next_task(self):
        failed = next(e for kind, e in tick(record(), verdict="failed").staged
                      if kind == "evidence")
        for evidence, verb in ((None, "request_patch"), (failed["evidence_id"], "request_repair")):
            with self.subTest(verb=verb):
                rec = record("fix_needed", last_ci_evidence_id=evidence)
                ev = {evidence: failed} if evidence else {}
                out = tick(rec, feedback=REVIEW, verdict="failed", evidence=ev)
                after = final(out, rec)
                self.assertEqual(kinds(out)[0], "record_actionable_review")
                review = next(e for kind, e in out.staged if kind == "events")
                self.assertEqual((review["details"]["from_state"], review["details"]["to_state"]),
                                 ("development.fix_needed", "development.fix_needed"))
                self.assertEqual(review["revision_bumped"], True)
                self.assertEqual(after["processed_review_ids"], [77])
                self.assertEqual(after["last_ci_evidence_id"], evidence)
                self.assertNotIn("record_ci_failure", kinds(out))
                self.assertEqual(kinds(out)[1:], [verb])
                self.assertIn("review-2-1-77", after["active_task"]["feedback_evidence_ids"])
                self.assertEqual(after["revision"], rec["revision"] + 1)

    def test_a_review_on_a_paused_record_while_task_is_due_is_read_after_the_resume(self):
        """While paused nothing new starts: a review that would bump the
        revision is not recorded (its ids stay unfenced) and no task is
        requested; the resume reads it again and records it."""
        paused = apply_command(record("fix_needed"),
                               commands.parse('/upstreaming pause reason="hold"'))
        self.assertTrue(paused.accepted)
        rec = paused.record
        out = tick(rec, feedback=REVIEW, verdict="failed")
        self.assertEqual(kinds(out), [])
        self.assertEqual(final(out, rec), rec)
        self.assertIn("contribution is paused",
                      out.report["observation"][0]["review_feedback_deferred"])
        resumed = apply_command(rec, commands.parse(
            f'/upstreaming resume revision={rec["revision"]} reason="go"'))
        self.assertTrue(resumed.accepted, resumed.reason)
        out = tick(resumed.record, feedback=REVIEW, verdict="failed")
        self.assertEqual(kinds(out)[0], "record_actionable_review")
        self.assertEqual(final(out, resumed.record)["active_task"]["feedback_evidence_ids"],
                         ["review-2-1-77"])

    def test_review_feedback_is_not_ci_evidence(self):
        rec = record(last_ci_evidence_id=None)
        out = tick(rec, feedback=REVIEW, verdict="passed")
        after = final(out, rec)
        # The review is answered by a patch task that carries it.
        self.assertEqual(kinds(out), ["record_actionable_review", "request_patch"])
        self.assertEqual(final(out, rec)["active_task"]["feedback_evidence_ids"],
                         ["review-2-1-77"])
        review = next(e for kind, e in out.staged if kind == "events")
        self.assertEqual(review["to"]["activity"], "fix_needed")
        self.assertIsNone(after["last_ci_evidence_id"])
        self.assertEqual(after["pending_feedback_evidence_ids"], ["review-2-1-77"])
        self.assertEqual(after["processed_review_ids"], [77])
        self.assertEqual(after["revision"], rec["revision"] + 1)

    def test_a_ci_failure_with_a_review_is_recorded_first_and_the_repair_carries_both(self):
        rec = record()
        out = tick(rec, feedback=REVIEW, verdict="failed")
        self.assertEqual(kinds(out),
                         ["record_ci_failure", "record_actionable_review", "request_repair"])
        after = final(out, rec)
        evidence = [e for kind, e in out.staged if kind == "evidence"
                    and e["evidence_id"].startswith("ci-")]
        self.assertEqual(len(evidence), 1)
        self.assertEqual(after["last_ci_evidence_id"], evidence[0]["evidence_id"])
        review = [e for kind, e in out.staged if kind == "events"][1]
        self.assertEqual((review["details"]["from_state"], review["details"]["to_state"]),
                         ("development.fix_needed", "development.fix_needed"))
        work = after["active_task"]
        self.assertEqual((work["task"], work["feedback_evidence_ids"]),
                         ("development_repair", ["review-2-1-77"]))
        self.assertIn(evidence[0]["evidence_id"], work["reason_ids"])
        self.assertEqual(after["processed_review_ids"], [77])
        # The request charges `task_total` only: the failing job has no
        # count of its own, and `failed_tasks` is charged when the task ends.
        request = [e for kind, e in out.staged if kind == "events"][2]
        self.assertEqual(request["details"]["charged"], ["task_total"])
        self.assertEqual(after["budget"]["attempts_used"], rec["budget"]["attempts_used"] + 1)
        self.assertEqual(after["budget"]["failed_tasks"], rec["budget"]["failed_tasks"])

    def test_a_review_without_a_ci_failure_is_recorded_alone(self):
        for name, kw in (("pending", {"verdict": "pending"}), ("passed", {"verdict": "passed"}),
                         ("interrupted", {"ci": lost_ci(), "lost": [1]})):
            with self.subTest(ci=name):
                rec = record(last_ci_evidence_id=None)
                out = tick(rec, feedback=REVIEW, **kw)
                self.assertEqual(kinds(out), ["record_actionable_review", "request_patch"])
                after = final(out, rec)
                self.assertIsNone(after["last_ci_evidence_id"])
                self.assertEqual(after["active_task"]["feedback_evidence_ids"],
                                 ["review-2-1-77"])
                # No CI evidence is staged and no rerun is asked for.
                self.assertEqual([e for kind, e in out.staged if kind == "evidence"
                                  and e["evidence_id"].startswith("ci-")], [])
                self.assertIsNone(after.get("ci_rerun"))

    def test_a_ci_failure_returns_to_development_without_a_revision_bump(self):
        rec = record()
        out = tick(rec, verdict="failed")
        after = final(out, rec)
        self.assertEqual(kinds(out)[0], "record_ci_failure")
        self.assertEqual(after["revision"], rec["revision"])
        self.assertTrue(after["last_ci_evidence_id"].startswith("ci-2-777-1"))
        # The same tick requests the repair for the failing job.
        self.assertEqual(kinds(out)[1:], ["request_repair"])

    def test_a_new_head_restarts_the_rerun_counts(self):
        rec = record(budget=dict(contribution()["budget"],
                                 reruns={"head_sha": SHA_A, "count": 3}))
        out = tick(rec, head=SHA_B)
        after = final(out, rec)
        self.assertEqual(kinds(out), ["record_head_change"])
        self.assertEqual(after["budget"]["reruns"],
                         {"head_sha": SHA_B, "count": 0})
        self.assertEqual(after["revision"], rec["revision"] + 1)

    def test_a_development_pr_that_does_not_match_waits_for_a_human(self):
        rec = record()
        out = tick(rec, pull="development PR 1 has its head in another repository")
        after = final(out, rec)
        self.assertEqual(kinds(out), ["record_pr_mismatch"])
        self.assertEqual((engine.state_key(after), after["pending_human_action"]["kind"]),
                         ("development.waiting_human", "development_pr_mismatch"))
        # The wait is not observed; the resume returns to fix_needed.
        self.assertEqual(tick(after, verdict="failed").staged, [])
        resumed = apply_command(after, commands.parse(
            f"/upstreaming resume revision={after['revision']} reason=fixed"))
        self.assertEqual((resumed.event["kind"], engine.state_key(resumed.record)),
                         ("resume_development", "development.fix_needed"))

    def test_a_pull_request_mismatch_is_read_from_github(self):
        class Api:
            def __init__(self, pr):
                self.pr = pr

            def get(self, path):
                if self.pr is None:
                    raise collect.CollectError("HTTP 404")
                return self.pr

        rec = record()
        good = {"number": 1, "head": {"ref": "riscv64-dev", "repo": {"id": 2}}, "base": {"ref": "main"}}
        self.assertIsNone(collect.development_pull_problem(Api(good), rec))
        for pr in (None, dict(good, number=2), dict(good, head={"ref": "x", "repo": {"id": 2}}),
                   dict(good, head={"ref": "riscv64-dev", "repo": {"id": 3}}),
                   dict(good, base={"ref": "other"})):
            with self.subTest(pr=pr):
                self.assertTrue(collect.development_pull_problem(Api(pr), rec))
        self.assertEqual(collect.development_review_feedback(Api(None), rec, [OWNER["id"]],
                                                             check_pull=True),
                         {"pr_mismatch": "development PR 1 does not exist"})
        # A closed or merged PR does not match.
        self.assertEqual(collect.development_pull_problem(Api(dict(good, state="closed")), rec),
                         "development PR 1 is closed")
        self.assertEqual(collect.development_pull_problem(
            Api(dict(good, state="closed", merged=True)), rec), "development PR 1 is closed")
        self.assertIsNone(collect.development_pull_problem(Api(dict(good, state="open")), rec))
        self.assertIsNone(collect.development_pull_problem(Api(good), rec))
        self.assertEqual(collect.development_review_feedback(
            Api(dict(good, state="closed")), rec, [OWNER["id"]], check_pull=True),
            {"pr_mismatch": "development PR 1 is closed"})

    def test_a_closed_development_pr_waits_for_a_human(self):
        rec = record()
        out = tick(rec, pull="development PR 1 is closed")
        after = final(out, rec)
        self.assertEqual(kinds(out), ["record_pr_mismatch"])
        self.assertEqual((engine.state_key(after), after["pending_human_action"]["kind"]),
                         ("development.waiting_human", "development_pr_mismatch"))
        # A rerun still to be requested is no exemption: the PR is read first.
        busy = record(ci_rerun=ci_rerun.recorded(SHA_A, [{"run_id": 777, "from_attempt": 1}]))
        out = tick(busy, pull="development PR 1 is closed")
        self.assertEqual(kinds(out), ["record_pr_mismatch"])

    def test_ci_waiting_for_approval_is_not_a_state(self):
        rec = record()
        snapshot = ci_snapshot(SHA_A, "passed")
        snapshot.runs[0]["conclusion"] = "action_required"
        with mock.patch("pipeline.observe_ci.collect.branch_head", return_value={"head": SHA_A}), \
                mock.patch("pipeline.observe_ci.collect.development_review_feedback", return_value=None), \
                mock.patch("pipeline.observe_ci.collect.ci_snapshot", return_value=snapshot):
            observed = observe_ci.observe(object(), contributions={"c": rec}, contracts={}, policy=POLICY, now=NOW)
        self.assertEqual(observed.staged, [])
        self.assertEqual(observed.report[0]["ci"]["state"], "access_wait")

    def test_a_head_that_moved_while_task_is_due_waits_for_its_ci(self):
        """A push while a task is due takes `record_head_change` from
        `development.fix_needed` to `development.waiting_ci`: the new head
        is recorded at a new revision, the CI evidence of the old head is
        cleared, the rerun counts start again, and no task is requested in
        the tick. The CI of the new head is then read."""
        rec = record("fix_needed", last_ci_evidence_id="ci-old",
                     budget=dict(record()["budget"],
                                 reruns={"head_sha": SHA_A, "count": 1}))
        out = tick(rec, head=SHA_B)
        after = final(out, rec)
        self.assertEqual(kinds(out), ["record_head_change"])
        self.assertEqual(out.report["requested_effects"], [])
        self.assertEqual((engine.state_key(after), after["revision"], after["fork"]["head_sha"],
                          after["last_ci_evidence_id"]),
                         ("development.waiting_ci", rec["revision"] + 1, SHA_B, None))
        self.assertEqual(after["budget"]["reruns"],
                         {"head_sha": SHA_B, "count": 0})
        self.assertNotIn("next_poll_at", after)
        # A failure on the new head is recorded in the same tick, and the
        # repair is requested for the new head.
        failed = tick(rec, head=SHA_B, verdict="failed")
        self.assertEqual(kinds(failed), ["record_head_change", "record_ci_failure", "request_repair"])
        self.assertEqual(final(failed, rec)["fork"]["head_sha"], SHA_B)
        self.assertEqual(failed.report["requested_effects"][0]["expected_head"], SHA_B)
        # An unchanged head is not read: a task is requested for it.
        out = tick(dict(rec, last_ci_evidence_id=None), head=SHA_A)
        self.assertEqual(kinds(out), ["request_patch"])

    def test_a_push_while_task_is_due_for_a_review_is_answered_after_ci_passes(self):
        """A push while a task is due for a review keeps the review pending;
        once CI passes on the new head, `return_for_feedback` makes a task due
        again and the repair that carries the review is requested."""
        rec = record("fix_needed", pending_feedback_evidence_ids=["review-1"])
        out = tick(rec, head=SHA_B, verdict="passed")
        self.assertEqual(kinds(out), ["record_head_change", "return_for_feedback",
                                      "request_patch"])
        after = final(out, rec)
        returned = next(e for k, e in out.staged
                        if k == "events" and e["kind"] == "return_for_feedback")
        self.assertTrue(returned["revision_bumped"])
        self.assertEqual(returned["details"]["feedback"], ["review-1"])
        self.assertEqual(engine.state_key(after), "development.agent_running")
        self.assertEqual(after["revision"], rec["revision"] + 2)
        self.assertEqual(after["pending_feedback_evidence_ids"], ["review-1"])
        self.assertEqual(after["last_ci_evidence_id"], returned["details"]["evidence_id"])
        work = after["active_task"]
        self.assertEqual((work["task"], work["feedback_evidence_ids"]),
                         ("development_repair", ["review-1"]))
        effect = out.report["requested_effects"][0]
        self.assertEqual(effect["expected_head"], SHA_B)
        self.assertIn("review-1", effect["reason_ids"])
        self.assertIn(after["last_ci_evidence_id"], effect["reason_ids"])
        # The task is not the one that would have been requested for the old head.
        before = tick(rec, head=SHA_A)
        self.assertEqual(kinds(before), ["request_patch"])
        self.assertNotEqual(final(before, rec)["active_task"]["dedupe_key"], work["dedupe_key"])
        # A failure on the new head is one repair carrying both.
        failed = tick(rec, head=SHA_B, verdict="failed")
        self.assertEqual(kinds(failed), ["record_head_change", "record_ci_failure",
                                         "request_repair"])
        self.assertEqual(final(failed, rec)["active_task"]["feedback_evidence_ids"],
                         ["review-1"])
        # While CI on the new head is pending, nothing more is decided.
        pending = tick(rec, head=SHA_B, verdict="pending")
        self.assertEqual(kinds(pending), ["record_head_change"])
        self.assertEqual(engine.state_key(final(pending, rec)), "development.waiting_ci")

    def test_passing_ci_with_pending_feedback_is_bounded_by_task_total(self):
        """Tests that pass on the head start `failed_tasks` again, also when
        feedback is pending (`return_for_feedback`), so the task the feedback
        asks for is requested; the cycle through `return_for_feedback` is
        bounded by `task_total`, which ends in the human wait."""
        limit = lifecycle.budget_limit("failed_tasks", POLICY)
        rec = record(pending_feedback_evidence_ids=["review-1"],
                     budget=dict(record()["budget"], failed_tasks=limit))
        out = tick(rec, verdict="passed")
        self.assertEqual(kinds(out), ["return_for_feedback", "request_patch"])
        requested = final(out, rec)
        self.assertEqual(engine.state_key(requested), "development.agent_running")
        self.assertEqual(requested["budget"]["failed_tasks"], 0)
        # Without passing tests the spent counter waits for a human.
        due = record("fix_needed", pending_feedback_evidence_ids=["review-1"],
                     budget=dict(record()["budget"], failed_tasks=limit))
        out = tick(due, observe=False)
        self.assertEqual(kinds(out), ["exhaust_failed_tasks"])
        self.assertEqual(final(out, due)["pending_human_action"]["counter"], "failed_tasks")
        total = lifecycle.budget_limit("task_total", POLICY)
        rec = record(pending_feedback_evidence_ids=["review-1"],
                     budget=dict(record()["budget"], attempts_used=total))
        out = tick(rec, verdict="passed")
        self.assertEqual(kinds(out), ["return_for_feedback", "exhaust_task_total"])
        after = final(out, rec)
        self.assertEqual((engine.state_key(after), after["pending_human_action"]["kind"]),
                         ("development.waiting_human", "task_budget_exhausted"))

    def test_passing_ci_with_pending_feedback_while_paused_requests_no_task(self):
        rec = record(pending_feedback_evidence_ids=["review-1"], paused=True,
                     paused_reason="hold", paused_by="human", paused_at=NOW)
        # While paused the CI result is read but the record is not moved on:
        # the resume takes the next step.
        out = tick(rec, verdict="passed")
        self.assertEqual(kinds(out), [])
        after = final(out, rec)
        self.assertEqual((engine.state_key(after), after["active_task"]),
                         ("development.waiting_ci", None))
        resumed = apply_command(after, commands.parse(
            f'/upstreaming resume revision={after["revision"]} reason="go"'))
        self.assertTrue(resumed.accepted, resumed.reason)
        out = tick(resumed.record, verdict="passed", now=T + timedelta(minutes=10))
        self.assertEqual(kinds(out), ["return_for_feedback", "request_patch"])
        self.assertEqual(final(out, resumed.record)["active_task"]["feedback_evidence_ids"],
                         ["review-1"])

    def test_passing_ci_with_pending_feedback_behind_a_pending_rerun_waits(self):
        asked = [{"run_id": 777, "from_attempt": 1}]
        # A rerun of the head still to be requested: nothing is decided from
        # CI on the head, whatever the snapshot shows.
        rec = record(pending_feedback_evidence_ids=["review-1"],
                     ci_rerun=ci_rerun.recorded(SHA_A, asked))
        self.assertIsNotNone(ci_rerun.pending(rec))
        out = tick(rec, verdict="passed")
        self.assertEqual(kinds(out), [])
        self.assertEqual(engine.state_key(final(out, rec)), "development.waiting_ci")
        self.assertIn("behind a confirmed rerun", out.report["observation"][0]["note"])
        # A rerun asked for on an earlier head and not answered yet: passing
        # CI on the head neither nominates nor returns for feedback.
        for pending in (["review-1"], []):
            with self.subTest(pending=pending):
                rec = record(pending_feedback_evidence_ids=pending,
                             ci_rerun=ci_rerun.recorded(SHA_B, asked))
                out = tick(rec, verdict="passed")
                self.assertEqual(kinds(out), [])
                self.assertEqual(engine.state_key(final(out, rec)), "development.waiting_ci")
                self.assertIn("still to be requested",
                              out.report["observation"][0]["handoff_deferred"])

    def test_the_runner_label_contract_counts_for_an_executed_job_only(self):
        contract = {"required_job_patterns": ["riscv64"], "expected_wheels": [],
                    "required_runner_label": "other-label"}
        rec = record()
        with mock.patch("pipeline.observe_ci.contract_for", return_value=contract):
            # An executed job on a runner without the label is a failure.
            out = tick(rec, verdict="passed")
            self.assertEqual(kinds(out)[0], "record_ci_failure")
            # A job that lost its runner or was cancelled did not execute:
            # the label check does not apply. The first is rerun; the second
            # is a repair for the cancel, never a runner-label failure.
            out = tick(rec, ci=lost_ci(), lost=[1])
            self.assertEqual(kinds(out), ["rerun_interrupted_ci"])
            out = tick(rec, ci=interrupted_ci())
            self.assertEqual(kinds(out)[0], "record_ci_cancelled")
            self.assertNotIn("runner-label", " ".join(
                out.report["observation"][0]["ci"]["problems"]))

    def test_green_ci_at_the_gate_changes_nothing(self):
        from tests.helpers import awaiting_submission
        gate = awaiting_submission()
        out = tick(gate, verdict="passed")
        self.assertEqual([kind for kind, _ in out.staged], ["evidence"])
        self.assertEqual(kinds(out), [])

    def test_a_job_cancelled_at_the_gate_is_a_repair(self):
        """CI can start again on the candidate head at the gate; a job no
        runner took there would stop the submission, so it is repaired."""
        from tests.helpers import awaiting_submission
        gate = awaiting_submission()
        out = tick(gate, ci=interrupted_ci(), cancels={1: "no_runner"})
        self.assertEqual(kinds(out), ["record_ci_cancelled", "request_repair"])
        after = final(out, gate)
        self.assertEqual(engine.state_key(after), "development.agent_running")
        self.assertEqual(after["revision"], gate["revision"] + 1)
        self.assertEqual((after["handoff_request"], after["pending_human_action"]), (None, None))
        # One evidence record of the head, with the cause of the cancel.
        [ev] = [e for kind, e in out.staged if kind == "evidence"
                and e["evidence_id"].startswith("ci-")]
        self.assertEqual(after["last_ci_evidence_id"], ev["evidence_id"])
        self.assertEqual(ev["ci"]["jobs"][0]["cancel_cause"], "no_runner")
        # A review observed with the cancel is carried by the repair.
        out = tick(gate, ci=interrupted_ci(), feedback=REVIEW, cancels={1: "no_runner"})
        self.assertEqual(kinds(out), ["record_ci_cancelled", "record_actionable_review",
                                      "request_repair"])

    def test_a_cancel_without_an_outcome_keeps_the_gate(self):
        from tests.helpers import awaiting_submission
        for cause in ("fail_fast", "concurrency"):
            with self.subTest(cause=cause):
                snapshot = ci_snapshot(SHA_A, "passed")
                snapshot.jobs_by_run[777].append(dict(
                    snapshot.jobs_by_run[777][0], id=2, name="Build - other",
                    conclusion="cancelled"))
                out = tick(awaiting_submission(), ci=snapshot, cancels={2: cause})
                self.assertEqual(kinds(out), [])
                self.assertEqual(out.report["observation"][0]["ci"]["state"], "passed")


class TestDispatchAndWorkRecovery(unittest.TestCase):
    def test_a_run_that_never_starts_is_retried_then_waits_for_a_human(self):
        rec = running(active_task=dict(WORK, dedupe_key="example--proj/12@g0.r0:development_repair",
                                       requested_at="2026-11-23T08:00:00+00:00",
                                       launched_at="2026-11-23T08:00:00+00:00"))
        current = rec
        attempts = []
        for _ in range(lifecycle.budget_limit("failed_tasks", POLICY)):
            out = tick(current, observe=False, runs=[{"id": "1", "name": "other"}],
                       evidence=helpers.committed_history(current, POLICY))
            current = final(out, current)
            attempts.append(kinds(out))
            if current.get("active_task"):
                current = dict(current, active_task=dict(
                    current["active_task"], launched_at="2026-11-23T08:00:00+00:00"))
        self.assertEqual(attempts[0], ["allocate_task_retry"])
        self.assertEqual(attempts[-1], ["exhaust_failed_tasks"])
        self.assertEqual((engine.state_key(current), current["active_task"],
                          current["pending_human_action"]["kind"]),
                         ("development.waiting_human", None, "task_failed"))

    def test_task_waiting_for_its_history_is_not_launched_or_charged(self):
        """A task whose history is not committed is not launched and charges
        nothing; once ``tick.HISTORY_WAIT`` has passed since the request
        an alert says so."""
        rec = running(active_task=dict(WORK, dedupe_key="example--proj/12@g0.r0:development_repair",
                                       requested_at="2026-11-23T08:00:00+00:00",
                                       tracking_issue=FROZEN_ISSUE))
        runs = [{"id": "1", "name": "other", "status": "completed"}]
        out = tick(rec, observe=False, runs=runs, now=datetime.fromisoformat(
            "2026-11-23T08:30:00+00:00"))
        self.assertEqual((out.staged, out.report["task_launches"]), ([], []))
        self.assertEqual(out.report["task_recovery"][0]["decision"],
                         "waiting for the history and the task file of the task")
        self.assertNotIn("alert", out.report["task_recovery"][0])
        late = tick(rec, observe=False, runs=runs, now=datetime.fromisoformat(
            "2026-11-23T08:00:00+00:00") + tick_module.HISTORY_WAIT)
        self.assertEqual(kinds(late), [])
        self.assertIn("is not recorded 2 hours after it was requested",
                      late.report["task_recovery"][0]["alert"])

    def test_task_whose_task_file_cannot_be_built_is_held_not_charged(self):
        """A task allocated by code that did not check that its task can be
        built is a failure of the pipeline: nothing is launched, charged or
        waited for, and the alert says so, until the pipeline code changes."""
        rec = running(active_task=dict(WORK, dedupe_key="example--proj/12@g0.r0:development_repair",
                                       requested_at=T.isoformat()))
        out = tick(rec, observe=False, runs=[{"id": "1", "name": "other"}],
                   now=T + timedelta(hours=1))
        self.assertEqual((out.staged, out.report["task_launches"]), ([], []))
        [entry] = out.report["task_recovery"]
        self.assertIn("held: the task file could not be built", entry["decision"])
        self.assertIn("no frozen tracking-issue description", entry["alert"])
        self.assertIn("not of the contribution", entry["alert"])
        self.assertIn("no frozen tracking-issue description", entry["held"]["task_file"])
        self.assertIn(entry["alert"], [a["alert"] for a in out.report["controller"]["alerts"]])
        # Once its task file is committed it waits for its launch.
        rec["active_task"]["tracking_issue"] = FROZEN_ISSUE
        evidence = helpers.committed_history(rec, POLICY)
        out = tick(rec, observe=False, runs=[{"id": "1", "name": "other"}], evidence=evidence,
                   now=T + timedelta(hours=1))
        self.assertEqual(out.report["task_recovery"][0]["decision"], "waiting for its launch")

    def test_a_launch_that_shows_no_run_waits_for_the_start_bound(self):
        """A launched task whose run is not listed is waited for
        `lifecycle.TASK_RUN_START_MINUTES` after its launch, without a row
        and without a charge."""
        rec = running(active_task=dict(WORK, dedupe_key="example--proj/12@g0.r0:development_repair",
                                       requested_at=T.isoformat(), launched_at=T.isoformat()))
        history = helpers.committed_history(rec, POLICY)
        for minutes in (1, 15, 29):
            with self.subTest(minutes=minutes):
                out = tick(rec, observe=False, evidence=history, runs=[{"id": "1", "name": "x"}],
                           now=T + timedelta(minutes=minutes))
                self.assertEqual(out.staged, [])
        out = tick(rec, observe=False, evidence=history, runs=[{"id": "1", "name": "x"}],
                   now=T + timedelta(minutes=lifecycle.TASK_RUN_START_MINUTES))
        self.assertEqual(kinds(out), ["allocate_task_retry"])

    def test_terminal_task_is_reallocated_within_its_budget(self):
        rec = running(active_task=dict(WORK, dedupe_key="example--proj/12@g0.r0:development_repair"))
        out = tick(rec, observe=False, queue={rec["active_task"]["dedupe_key"]:
                                              "completed"})
        self.assertEqual(kinds(out), ["allocate_task_retry"])
        self.assertEqual(final(out, rec)["active_task"]["attempt"], 2)

    def test_no_deadline_ends_requested_task(self):
        rec = running(active_task=dict(WORK, deadline_at="2026-11-01T00:00:00+00:00"))
        out = tick(rec, observe=False)
        self.assertEqual((out.staged, out.report.get("timed_out_task")), ([], None))


JOB = "Build - ubuntu-24.04-riscv (riscv64)"


def observed_ci_id(attempt=1):
    """The evidence id observation records for the fixture's CI run."""
    return observe_ci._evidence_id(2, {"id": 777, "run_attempt": attempt})


def attempt_tick(rec, attempt, verdict, **kw):
    """``tick`` with the fixture's CI run at ``attempt``."""
    snapshot = ci_snapshot(SHA_A, verdict)
    snapshot.runs[0]["run_attempt"] = attempt
    return tick(rec, verdict=verdict, ci=snapshot, **kw)


def submitted(output):
    return [e["dedupe_key"] for e in output.report["requested_effects"]
            if e["type"] == "submit_task"]


class TestCiRerun(unittest.TestCase):
    """`request_ci_rerun` is taken once the trusted publication job reran the
    failed jobs on the exact head and read the new attempt back (or found
    nothing to rerun); a `no_change` Result without that receipt is a
    failed publication, which the publish-only retry performs."""

    def setUp(self):
        failing = observed_ci_id()
        self.evidence = {failing: ci_record(failing, SHA_A, failing=JOB)}
        due = record("fix_needed", last_ci_evidence_id=failing)
        out = tick(due, observe=False, evidence=self.evidence)
        self.assertEqual(kinds(out), ["request_repair"])
        self.running = final(out, due)
        self.work = self.running["active_task"]["dedupe_key"]
        self.assertEqual(submitted(out), [self.work])

    def result(self, outcome):
        return dict(outcome, task={"contribution_id": self.running["contribution_id"],
                                   "revision": self.running["revision"], "generation": 0,
                                   "dedupe_key": self.work, "task": "development_repair"})

    def test_a_review_behind_a_confirmed_rerun_is_recorded_alone(self):
        out = tick(self.running, [self.result(rerun_outcome(self.running))], verdict="failed",
                   evidence=self.evidence)
        waiting = final(out, self.running)
        later = tick(waiting, feedback=REVIEW, verdict="failed", evidence=self.evidence,
                     now=T + timedelta(minutes=10))
        self.assertEqual(kinds(later)[:1], ["record_actionable_review"])
        self.assertNotIn("record_ci_failure", kinds(later))
        after = final(later, waiting)
        self.assertEqual(engine.state_key(after)[:len("development.")], "development.")
        self.assertIsNone(after["last_ci_evidence_id"])
        self.assertEqual(after["pending_feedback_evidence_ids"], ["review-2-1-77"])

    def test_a_confirmed_rerun_is_awaited_then_acted_on(self):
        out = tick(self.running, [self.result(rerun_outcome(self.running))], verdict="failed",
                   evidence=self.evidence)
        self.assertEqual(kinds(out), ["request_ci_rerun"])
        waiting = final(out, self.running)
        self.assertEqual(waiting["ci_rerun"]["runs"],
                         [{"run_id": 777, "from_attempt": 1, "run_attempt": 2}])
        self.assertIsNone(ci_rerun.pending(waiting))
        self.assertEqual((engine.state_key(waiting), waiting["pending_human_action"]),
                         ("development.waiting_ci", None))
        self.assertIn("behind a confirmed rerun", out.report["observation"][0]["note"])
        self.assertEqual(submitted(out), [])
        # The snapshot still shows the failed attempt 1: nothing is decided.
        queue = {self.work: "completed"}
        for minutes in (10, 20):
            later = tick(waiting, verdict="failed", evidence=self.evidence, queue=queue,
                         now=T + timedelta(minutes=minutes))
            self.assertEqual((kinds(later), submitted(later)), ([], []))
            waiting = final(later, waiting)
        # The new attempt fails: a repair task under an id other than the task
        # that returned the Result.
        out = attempt_tick(waiting, 2, "failed", evidence=self.evidence, queue=queue,
                           now=T + timedelta(minutes=70))
        self.assertEqual(kinds(out), ["record_ci_failure", "request_repair"])
        [repair] = submitted(out)
        self.assertEqual(repair, self.work.replace(".r0:", ".r0.rerun1:"))
        # The new attempt passes: the head is nominated.
        out = attempt_tick(waiting, 2, "passed", evidence=self.evidence)
        self.assertEqual(kinds(out), ["nominate_for_handoff"])

    def test_nothing_to_rerun_records_the_same_failure_again(self):
        """No stall: with nothing rerun, the failing evidence of the head is
        recorded again, bounded by `test_reruns` and `failed_tasks`."""
        out = tick(self.running, [self.result(rerun_outcome(self.running, "nothing_to_rerun"))],
                   verdict="failed", evidence=self.evidence)
        self.assertEqual(kinds(out)[:2], ["request_ci_rerun", "record_ci_failure"])
        self.assertEqual(engine.state_key(final(out, self.running)), "development.agent_running")

    def test_a_result_without_a_receipt_is_not_usable(self):
        """A `no_change` Result whose run could not rerun the failed jobs
        leaves the task without a usable Result: a fresh graph is allocated
        within `failed_tasks`, and no human wait follows the first one."""
        rec = running(last_ci_evidence_id="ci-0")
        new, staged = tick_module.apply_publication(
            rec, dict(publication(rec, "no_change")), now=NOW, policy=POLICY,
            worker_run_id="555")
        events = [e for kind, e in staged if kind == "events"]
        self.assertEqual([e["kind"] for e in events], ["allocate_task_retry"])
        self.assertIn("the Result carries no CI rerun receipt", events[0]["details"]["why"])
        self.assertEqual((engine.state_key(new), new["active_task"]["attempt"]),
                         ("development.agent_running", 2))

    def test_a_receipt_for_another_head_is_not_a_receipt(self):
        rec = running(last_ci_evidence_id="ci-0")
        outcome = rerun_outcome(rec)
        outcome["rerun"]["head_sha"] = SHA_B
        new, staged = tick_module.apply_publication(rec, outcome, now=NOW, policy=POLICY,
                                                  worker_run_id="555")
        self.assertEqual([e["kind"] for kind, e in staged if kind == "events"],
                         ["allocate_task_retry"])

    def test_task_that_returned_a_result_is_never_allocated_again(self):
        """An allocation that would name a task whose run ended, or that
        returned a Result in this tick, is a task without a usable Result: a
        fresh task is allocated, never a relaunch."""
        from pipeline import tasks
        due = record("fix_needed", last_ci_evidence_id=observed_ci_id())
        key = tasks.task_key(due["contribution_id"], 0, due["revision"], "development_repair")
        fresh = tasks.task_key(due["contribution_id"], 0, due["revision"] + 1, "development_repair")
        out = tick(due, observe=False, evidence=self.evidence,
                   queue={key: "completed"})
        self.assertEqual(kinds(out), ["request_repair", "allocate_task_retry"])
        self.assertEqual(submitted(out), [fresh])
        out = tick(due, [dict(publication(due, "published"),
                              task={"contribution_id": due["contribution_id"],
                                    "revision": due["revision"], "generation": 0,
                                    "dedupe_key": key, "task": "development_repair"})],
                   observe=False, evidence=self.evidence)
        self.assertEqual(kinds(out)[-2:], ["request_repair", "allocate_task_retry"])
        self.assertNotIn("pause_on_processing_error", kinds(out))
        self.assertEqual(submitted(out), [fresh])


def lost_ci(attempt=1, failed_too=False):
    """The fixture's CI run with its required job 1 failed after it lost its
    runner (with job 1 in ``lost``)."""
    return interrupted_ci("failure", attempt=attempt, failed_too=failed_too)


def interrupted_ci(conclusion="cancelled", attempt=1, failed_too=False):
    """The fixture's CI run with its required job interrupted: cancelled, or
    failed after it lost its runner (``conclusion="failure"`` with job 1 in
    ``lost``). ``failed_too`` adds a required job that failed on its own."""
    snapshot = ci_snapshot(SHA_A, "failed")
    snapshot.runs[0].update(run_attempt=attempt, conclusion=conclusion)
    snapshot.jobs_by_run[777][0]["conclusion"] = conclusion
    if failed_too:
        snapshot.jobs_by_run[777].append(dict(snapshot.jobs_by_run[777][0], id=2,
                                              name="Test - riscv64", conclusion="failure"))
    return snapshot


def rerun_effect(rec, status=effects.CONFIRMED, attempt=2, **values):
    """The outcome of the effects pass for the rerun ``rec`` asks for
    (``effects.run``): ``confirmed`` with the attempt each run was read back
    at, else ``failed`` or ``stale``."""
    asked = rec["ci_rerun"]
    if status == effects.CONFIRMED:
        values["runs"] = [dict(r, run_attempt=attempt) for r in asked["runs"]]
    else:
        values.setdefault("reason", f"the rerun is {status}")
    return {rec["contribution_id"]: effects._outcome(
        rec, effects.CI_RERUN, status, head=asked["head_sha"], **values)}


class TestInterruptedRerun(unittest.TestCase):
    """A required job that lost its runner, with no job failed on its own
    and none cancelled, takes `rerun_interrupted_ci` in
    `development.waiting_ci`: the row records the runs to rerun and the
    attempt each is at in `ci_rerun` of the record, within
    `test_reruns`; the effects pass of the controller requests the
    rerun and the tick records the attempts read back beside the table;
    `exhaust_test_reruns` waits for a human. A cancelled job takes
    `record_ci_cancelled` instead (`TestCancelledCi`)."""

    @staticmethod
    def tick(rec, *args, **kw):
        """``tick`` with job 1 of the fixture classified as having lost
        its runner."""
        kw.setdefault("lost", [1])
        return tick(rec, *args, **kw)


    def asked(self, rec=None, **kw):
        rec = rec or record()
        out = self.tick(rec, ci=lost_ci(**kw))
        self.assertEqual(kinds(out), ["rerun_interrupted_ci"])
        after = final(out, rec)
        self.assertIsNotNone(ci_rerun.pending(after))
        return out, after

    def test_the_row_records_the_rerun_and_it_is_asked_for_once(self):
        out, rec = self.asked()
        self.assertEqual((engine.state_key(rec), rec["budget"]["reruns"]["count"]),
                         ("development.waiting_ci", 1))
        evidence_id = out.report["observation"][0]["evidence"]
        self.assertEqual(rec["ci_rerun"], {"head_sha": SHA_A, "evidence_id": evidence_id, "runs": [
            {"run_id": 777, "from_attempt": 1, "run_attempt": None}]})
        self.assertEqual(rec["ci_rerun"], ci_rerun.pending(rec))
        self.assertTrue(ci_rerun.awaited(rec, SHA_A, {777: 1}))
        self.assertEqual(out.report["observation"][0]["ci_rerun"], [777])
        [event] = [e for kind, e in out.staged if kind == "events"]
        self.assertEqual(event["details"]["charged"], ["test_reruns"])
        self.assertEqual(event["details"]["runs"], [{"run_id": 777, "from_attempt": 1}])
        # The tick requests nothing itself: the rerun is the effect the next
        # pass of the controller makes for the record.
        self.assertEqual(out.report["effects"], [])
        self.assertEqual(effects.due(rec, POLICY, T), effects.CI_RERUN)
        self.assertIsNone(effects.due(rec, policy(read_only=True), T))
        # While the rerun is still to be requested, interrupted CI changes
        # nothing and charges nothing.
        later = self.tick(rec, ci=lost_ci(), now=T + timedelta(minutes=2))
        self.assertEqual(later.staged, [])
        self.assertIn("CI is read again", later.report["observation"][0]["note"])

    def test_a_runner_loss_is_interrupted_and_a_real_failure_wins(self):
        self.asked()
        out = self.tick(record(), ci=lost_ci(failed_too=True))
        self.assertEqual(kinds(out)[:1], ["record_ci_failure"])
        # Without the runner-loss annotation the failed job is a failure.
        out = self.tick(record(), ci=lost_ci(), lost=())
        self.assertEqual(kinds(out)[:1], ["record_ci_failure"])

    def test_a_lost_runner_on_a_job_that_is_not_required_is_rerun_not_nominated(self):
        """The gate reads CI unclassified and calls a job that lost its
        runner failed, so development never nominates such a head: the job
        is interrupted and rerun within `test_reruns`."""
        snapshot = ci_snapshot(SHA_A, "passed")
        snapshot.jobs_by_run[777].append(dict(snapshot.jobs_by_run[777][0], id=2,
                                              name="Lint", conclusion="failure"))
        rec = record()
        out = self.tick(rec, ci=snapshot, lost=[2])
        self.assertEqual(kinds(out), ["rerun_interrupted_ci"])
        self.assertEqual(final(out, rec)["ci_rerun"]["runs"],
                         [{"run_id": 777, "from_attempt": 1, "run_attempt": None}])
        # Without the runner-loss annotation the same CI is a failure.
        out = self.tick(record(), ci=snapshot, lost=())
        self.assertEqual(kinds(out)[:1], ["record_ci_failure"])

    def test_a_confirmed_rerun_is_recorded_beside_the_table_and_awaited(self):
        _out, rec = self.asked()
        # The pass read the new attempt back: it is recorded, no row is
        # taken, and the snapshot behind the new attempt is awaited.
        out = self.tick(rec, ci=lost_ci(), effect_outcomes=rerun_effect(rec),
                   now=T + timedelta(minutes=2))
        self.assertEqual(kinds(out), [])
        after = final(out, rec)
        self.assertEqual(after["ci_rerun"], {
            "head_sha": SHA_A, "evidence_id": rec["ci_rerun"]["evidence_id"],
            "runs": [{"run_id": 777, "from_attempt": 1, "run_attempt": 2}]})
        self.assertIsNone(ci_rerun.pending(after))
        self.assertEqual((engine.state_key(after), after["revision"], after["budget"]),
                         ("development.waiting_ci", rec["revision"], rec["budget"]))
        self.assertEqual(out.report["effects"], [
            {"contribution": rec["contribution_id"], "effect": "ci_rerun",
             "status": "confirmed", "folded": True, "verb": "ci_rerun_recorded"}])
        schemas.validate("contribution", after)
        self.assertIsNone(effects.due(after, POLICY, T))
        later = self.tick(after, ci=lost_ci(), now=T + timedelta(minutes=3))
        self.assertEqual(later.staged, [])
        self.assertIn("behind a confirmed rerun", later.report["observation"][0]["note"])
        # The new attempt is interrupted again: rerun again, charged; it
        # passes: nominated.
        out = self.tick(after, ci=lost_ci(attempt=2))
        self.assertEqual(kinds(out), ["rerun_interrupted_ci"])
        again = final(out, after)
        self.assertEqual((again["budget"]["reruns"]["count"], again["ci_rerun"]["runs"]),
                         (2, [{"run_id": 777, "from_attempt": 2, "run_attempt": None}]))
        passing = ci_snapshot(SHA_A, "passed")
        passing.runs[0]["run_attempt"] = 2
        out = self.tick(after, ci=passing, lost=())
        self.assertEqual(kinds(out), ["nominate_for_handoff"])

    def test_an_outcome_for_another_revision_or_state_is_not_folded(self):
        _out, rec = self.asked()
        for name, change in (("revision", {"revision": rec["revision"] + 1}),
                             ("state", {"state": "development.fix_needed"})):
            with self.subTest(name):
                [outcome] = rerun_effect(rec).values()
                out = self.tick(rec, ci=lost_ci(), effect_outcomes={
                    rec["contribution_id"]: dict(outcome, **change)})
                self.assertEqual(out.staged, [])
                self.assertFalse(out.report["effects"][0]["folded"])

    def test_failed_reruns_exhaust_the_budget_and_resume_ci_reruns_again(self):
        _out, rec = self.asked()
        limit = lifecycle.budget_limit("test_reruns", POLICY)
        now = T
        for count in range(1, limit + 1):
            self.assertEqual(rec["budget"]["reruns"]["count"], count)
            # The rerun could not be requested or read back: no row, no
            # count of `github_failures`; the rerun is cleared.
            now += timedelta(minutes=6)
            status = effects.FAILED if count % 2 else effects.STALE
            out = self.tick(rec, ci=lost_ci(), effect_outcomes=rerun_effect(rec, status),
                       now=now)
            self.assertEqual(kinds(out), [])
            self.assertTrue(out.report["effects"][0]["folded"])
            cleared = final(out, rec)
            self.assertIsNone(cleared["ci_rerun"])
            self.assertEqual(cleared["budget"], rec["budget"])
            self.assertIsNone(effects.due(cleared, POLICY, T))
            # The next observation of the interrupted jobs asks again within
            # `test_reruns`, then waits for a human.
            now += timedelta(minutes=6)
            out = self.tick(cleared, ci=lost_ci(), now=now)
            rec = final(out, cleared)
            if count < limit:
                self.assertEqual(kinds(out), ["rerun_interrupted_ci"])
        self.assertEqual(kinds(out), ["exhaust_test_reruns"])
        self.assertEqual((engine.state_key(rec), rec["pending_human_action"]["kind"],
                          rec["pending_human_action"]["counter"], rec["ci_rerun"]),
                         ("development.waiting_human", "ci_interrupted", "test_reruns",
                          None))
        # `resume_ci` restarts the counter, and the next observation reruns.
        out = apply_command(rec, commands.parse(
            f"/upstreaming resume revision={rec['revision']} reason=fixed"), policy_=POLICY)
        self.assertEqual(out.event["kind"], "resume_ci")
        resumed = out.record
        self.assertEqual(engine.state_key(resumed), "development.waiting_ci")
        self.assertEqual(resumed["budget"]["reruns"]["count"], 0)
        out, after = self.asked(resumed)
        self.assertEqual(after["budget"]["reruns"]["count"], 1)

    def test_a_paused_contribution_is_not_rerun(self):
        rec = record(paused=True, paused_reason="maintenance", paused_by="human",
                     paused_at=NOW)
        out = self.tick(rec, ci=lost_ci())
        self.assertEqual(kinds(out), [])
        self.assertIn("paused", out.report["observation"][0]["note"])

    def test_a_pause_holds_the_rerun_and_fences_no_command(self):
        """A rerun asked for before a pause is not requested while the
        contribution is paused, and it fences neither `park` nor a
        `resume`: the resume keeps the state and the rerun is due again."""
        _out, asked = self.asked()
        paused = apply_command(asked, commands.parse("/upstreaming pause reason=maintenance"),
                               policy_=POLICY).record
        self.assertTrue(paused["paused"])
        self.assertEqual(paused["ci_rerun"], asked["ci_rerun"])
        self.assertIsNone(effects.due(paused, POLICY, T))
        # An outcome of a pass that began before the pause is not folded.
        held = self.tick(paused, ci=lost_ci(), effect_outcomes=rerun_effect(paused),
                    now=T + timedelta(minutes=10))
        self.assertEqual(held.staged, [])
        self.assertFalse(held.report["effects"][0]["folded"])
        # Park is accepted.
        parked = apply_command(paused, commands.parse(
            f"/upstreaming park revision={paused['revision']} reason=later"),
            policy_=POLICY, now=NOW)
        self.assertIsNotNone(parked.event, parked)
        self.assertEqual(engine.state_key(parked.record).split(".")[0], "parked")
        self.assertIsNone(effects.due(parked.record, POLICY, T))
        # A resume after a long stop takes the same row as one at once: no
        # planning runs again.
        late = (datetime.fromisoformat(NOW) + timedelta(days=8)).isoformat()
        resumed = apply_command(paused, commands.parse(
            f"/upstreaming resume revision={paused['revision']} reason=back"),
            policy_=POLICY, now=late)
        self.assertEqual(resumed.event["kind"], "resume_pause")
        self.assertFalse(resumed.record.get("paused"))
        self.assertIsNone(resumed.record["refresh"])
        # A resume keeps the state and the rerun asked for, which is due
        # again and charged once.
        resumed = apply_command(paused, commands.parse(
            f"/upstreaming resume revision={paused['revision']} reason=back"),
            policy_=POLICY, now=NOW)
        self.assertEqual(resumed.event["kind"], "resume_pause")
        after = resumed.record
        self.assertEqual((engine.state_key(after), after["ci_rerun"],
                          after["budget"]["reruns"]["count"]),
                         ("development.waiting_ci", asked["ci_rerun"], 1))
        self.assertEqual(effects.due(after, POLICY, T), effects.CI_RERUN)
        out = self.tick(after, ci=lost_ci(), effect_outcomes=rerun_effect(after),
                   now=T + timedelta(minutes=30))
        self.assertEqual(kinds(out), [])
        self.assertIsNone(ci_rerun.pending(final(out, after)))

    def test_a_moved_head_leaves_the_rerun_stale(self):
        """A rerun asked for on a head the branch left is never requested:
        the pass finds it stale without a read or a token, and the tick
        clears it."""
        _out, rec = self.asked()
        out = self.tick(rec, ci=ci_snapshot(SHA_B, "pending"), head=SHA_B, lost=(),
                   now=T + timedelta(minutes=1))
        self.assertEqual(kinds(out), ["record_head_change"])
        moved = final(out, rec)
        self.assertEqual(moved["fork"]["head_sha"], SHA_B)
        # The rerun of the old head does not hold CI on the new head.
        self.assertFalse(ci_rerun.awaited(moved, SHA_B, {777: 1}))
        self.assertIsNotNone(ci_rerun.pending(moved))

        def no_mint(_permissions, _repositories):
            raise AssertionError("a stale rerun mints no token")

        outcomes = effects.run(None, [moved], {}, POLICY, no_mint, now=T)
        self.assertEqual((outcomes[moved["contribution_id"]]["effect"],
                          outcomes[moved["contribution_id"]]["status"]),
                         (effects.CI_RERUN, effects.STALE))
        out = self.tick(moved, ci=ci_snapshot(SHA_B, "pending"), head=SHA_B, lost=(),
                   effect_outcomes=outcomes,
                   now=T + timedelta(minutes=2))
        self.assertEqual(kinds(out), [])
        self.assertIsNone(final(out, moved)["ci_rerun"])


class TestCancelledCi(unittest.TestCase):
    """In development a cancelled job is a failure for the repair worker:
    a required job cancelled because no runner took it, because GitHub does
    not offer its runner, or for a cause not known, with no job failed on
    its own, takes `record_ci_cancelled` to `development.fix_needed`, and
    the repair task is requested; nothing is rerun. A job the fail-fast
    strategy of its matrix or a concurrency group cancelled is no outcome."""

    def test_a_cancelled_job_is_a_repair_not_a_rerun(self):
        for cause in ("no_runner", "unsupported_runner", "unknown"):
            with self.subTest(cause=cause):
                rec = record()
                out = tick(rec, ci=interrupted_ci(), cancels={1: cause})
                self.assertEqual(kinds(out), ["record_ci_cancelled", "request_repair"])
                after = final(out, rec)
                self.assertEqual(engine.state_key(after), "development.agent_running")
                self.assertEqual(after["active_task"]["task"], "development_repair")
                self.assertIsNone(after.get("ci_rerun"))
                self.assertEqual(after["budget"]["reruns"], rec["budget"]["reruns"])
                [ev] = [e for kind, e in out.staged if kind == "evidence"
                        and e["evidence_id"].startswith("ci-")]
                schemas.validate("evidence", ev)
                self.assertEqual(after["last_ci_evidence_id"], ev["evidence_id"])
                [job] = ev["ci"]["jobs"]
                self.assertEqual((job["executed"], job.get("interrupted"), job["cancel_cause"]),
                                 (False, True, cause))
                cancelled, request = [e for kind, e in out.staged if kind == "events"]
                self.assertEqual(cancelled["details"]["cancelled_jobs"],
                                 [{"name": job["name"], "cause": cause}])
                # The repair names the cancelled job, which no log is read for.
                self.assertEqual(request["details"]["cluster"], job["name"])
                self.assertEqual(request["details"]["charged"], ["task_total"])
                self.assertEqual(ci_logs.failing_jobs(ev), [])
                entry = task_history._ci_entry(ev)
                self.assertEqual((entry["failing_jobs"], entry["cancelled_jobs"]),
                                 ([], [{"name": job["name"], "cause": cause,
                                        "runner_labels": job["runner_labels"]}]))

    def test_fail_fast_and_concurrency_cancels_are_no_outcome(self):
        # A sibling the fail-fast strategy cancelled: the failure is the
        # job that failed, and the sibling is neither failing nor cancelled.
        snapshot = ci_snapshot(SHA_A, "failed")
        snapshot.jobs_by_run[777].append(dict(snapshot.jobs_by_run[777][0], id=2,
                                              name="Build - other", conclusion="cancelled"))
        rec = record()
        out = tick(rec, ci=snapshot, cancels={2: "fail_fast"})
        self.assertEqual(kinds(out), ["record_ci_failure", "request_repair"])
        [ev] = [e for kind, e in out.staged if kind == "evidence"
                and e["evidence_id"].startswith("ci-")]
        self.assertEqual(ev["ci"]["jobs"][1]["cancel_cause"], "fail_fast")
        self.assertNotIn("interrupted", ev["ci"]["jobs"][1])
        self.assertEqual(ci_evidence.cancelled_jobs(ev), [])
        request = [e for kind, e in out.staged if kind == "events"][1]
        self.assertEqual(request["details"]["cluster"], snapshot.jobs_by_run[777][0]["name"])
        # A job a concurrency group cancelled beside passing jobs: CI passes.
        snapshot = ci_snapshot(SHA_A, "passed")
        snapshot.jobs_by_run[777].append(dict(snapshot.jobs_by_run[777][0], id=2,
                                              name="Build - other", conclusion="cancelled"))
        out = tick(record(), ci=snapshot, cancels={2: "concurrency"})
        self.assertEqual(kinds(out), ["nominate_for_handoff"])
        # The same job cancelled for any other cause is a repair.
        out = tick(record(), ci=snapshot, cancels={2: "no_runner"})
        self.assertEqual(kinds(out), ["record_ci_cancelled", "request_repair"])

    def test_a_cancel_wins_over_a_lost_runner_and_a_failure_over_both(self):
        snapshot = lost_ci()
        snapshot.jobs_by_run[777].append(dict(snapshot.jobs_by_run[777][0], id=2,
                                              name="Build - macos", conclusion="cancelled"))
        out = tick(record(), ci=snapshot, lost=[1], cancels={2: "no_runner"})
        self.assertEqual(kinds(out), ["record_ci_cancelled", "request_repair"])
        snapshot = lost_ci(failed_too=True)
        snapshot.jobs_by_run[777].append(dict(snapshot.jobs_by_run[777][0], id=3,
                                              name="Build - macos", conclusion="cancelled"))
        out = tick(record(), ci=snapshot, lost=[1], cancels={3: "no_runner"})
        self.assertEqual(kinds(out)[:1], ["record_ci_failure"])
        request = [e for kind, e in out.staged if kind == "events"][-1]
        self.assertEqual(request["details"]["cluster"], "Test - riscv64")

    def test_a_review_observed_with_a_cancel_is_carried_by_the_repair(self):
        rec = record()
        out = tick(rec, ci=interrupted_ci(), feedback=REVIEW, cancels={1: "no_runner"})
        self.assertEqual(kinds(out), ["record_ci_cancelled", "record_actionable_review",
                                      "request_repair"])
        after = final(out, rec)
        self.assertEqual(after["active_task"]["task"], "development_repair")
        self.assertEqual(after["active_task"]["feedback_evidence_ids"], ["review-2-1-77"])

    def test_a_cancel_waits_for_a_rerun_still_to_be_requested(self):
        """Nothing is decided from a cancel while a rerun the record asks for
        is still to be requested: on the head (the snapshot is behind it),
        or on a head the branch left, until the effects pass clears it."""
        for head, note in ((SHA_A, "behind a confirmed rerun"), (SHA_B, "waits for the rerun")):
            with self.subTest(head=head):
                rec = record(ci_rerun={"head_sha": head, "evidence_id": "ci-2-777-1", "runs": [
                    {"run_id": 777, "from_attempt": 1, "run_attempt": None}]})
                out = tick(rec, ci=interrupted_ci(), cancels={1: "no_runner"})
                self.assertEqual(kinds(out), [])
                self.assertIn(note, out.report["observation"][0]["note"])

    def test_a_resume_of_a_wait_for_interrupted_ci_repairs_a_cancel(self):
        """A contribution that waits with `ci_interrupted` resumes with
        `resume_ci`, and the cancel CI on its head shows takes the repair."""
        rec = record("waiting_human", pending_human_action={
            "kind": "ci_interrupted", "counter": "test_reruns", "requested_at": NOW,
            "reminded_at": None, "escalated_at": None})
        out = apply_command(rec, commands.parse(
            f"/upstreaming resume revision={rec['revision']} reason=retry"), policy_=POLICY)
        self.assertEqual(out.event["kind"], "resume_ci")
        resumed = out.record
        out = tick(resumed, ci=interrupted_ci(), cancels={1: "no_runner"})
        self.assertEqual(kinds(out), ["record_ci_cancelled", "request_repair"])


class TestSpentWork(unittest.TestCase):
    """A row that keeps the revision can name a task whose graph already
    returned a Result or is terminal in the queue. That task is terminal
    without a usable Result: a fresh graph is allocated in the same tick
    (`allocate_task_retry`), or the contribution waits for a human
    (`exhaust_failed_tasks`), and the spent graph is never submitted."""

    def setUp(self):
        failing = observed_ci_id()
        self.evidence = {failing: ci_record(failing, SHA_A, failing=JOB)}

    def check(self, output):
        for kind, staged in output.staged:
            schemas.validate({"contributions": "contribution", "events": "event"}.get(kind, kind),
                             staged)
        self.assertEqual(output.report.get("failures") or [], [])

    def spent_repair(self):
        """A record waiting for CI at a revision whose repair task already
        ran: the graph of the repair task failing CI requests at the kept
        revision is completed in the queue."""
        waiting = record(last_ci_evidence_id=None)
        out = tick(waiting, verdict="failed", evidence=self.evidence)
        self.assertEqual(kinds(out), ["record_ci_failure", "request_repair"])
        key = final(out, waiting)["active_task"]["dedupe_key"]
        self.assertIn(f".r{waiting['revision']}:", key)
        return waiting, key, {key: "completed"}

    def test_spent_task_at_a_kept_revision_is_repaired_on_a_fresh_graph(self):
        waiting, key, queue = self.spent_repair()
        # The same head fails again, and the repair task at the kept
        # revision names the spent graph.
        out = tick(waiting, verdict="failed", evidence=self.evidence, queue=queue)
        self.check(out)
        self.assertEqual(kinds(out), ["record_ci_failure", "request_repair", "allocate_task_retry"])
        rec = final(out, waiting)
        self.assertEqual((engine.state_key(rec), rec["paused"], rec["revision"]),
                         ("development.agent_running", False, waiting["revision"] + 1))
        self.assertEqual(rec["active_task"]["attempt"], 2)
        # The allocation charges `task_total`, and the fresh graph charges
        # `failed_tasks` and `task_total` again.
        self.assertEqual(rec["budget"]["attempts_used"], waiting["budget"]["attempts_used"] + 2)
        charged = {e["kind"]: e["details"].get("charged") for kind, e in out.staged
                   if kind == "events"}
        self.assertIn("task_total", charged["request_repair"])
        self.assertEqual(set(charged["allocate_task_retry"]), {"failed_tasks", "task_total"})
        self.assertEqual(submitted(out), [rec["active_task"]["dedupe_key"]])
        self.assertNotIn(key, submitted(out))
        self.assertEqual(out.report["controller"]["spent_task"][0]["work"], key)

    def test_a_spent_task_with_task_total_spent_waits_for_a_human(self):
        waiting, key, queue = self.spent_repair()
        limit = lifecycle.budget_limit("task_total", POLICY)
        waiting = dict(waiting, budget=dict(waiting["budget"], attempts_used=limit - 1))
        out = tick(waiting, verdict="failed", evidence=self.evidence, queue=queue)
        self.check(out)
        self.assertEqual(kinds(out), ["record_ci_failure", "request_repair",
                                      "exhaust_failed_tasks"])
        rec = final(out, waiting)
        self.assertEqual((engine.state_key(rec), rec["active_task"],
                          rec["pending_human_action"]["kind"],
                          rec["pending_human_action"]["counter"]),
                         ("development.waiting_human", None, "task_failed", "task_total"))
        self.assertEqual(submitted(out), [])

    def test_a_stale_revision_result_in_upstream_review_is_revised_on_a_fresh_graph(self):
        # A revision Result that left the revision unchanged (`no_change` or
        # stale) is followed by failing CI at the same revision: the revision
        # task names the graph that already returned that Result.
        from pipeline import tasks
        rec = record("fix_needed", phase="upstream_review", revision=3,
                     last_ci_evidence_id=observed_ci_id())
        rec["upstream_pr"] = {"id": 9, "number": 9, "url": "https://github.com/example/proj/pull/9",
                              "head_repository_id": 2, "head_ref": "riscv64", "head_sha": SHA_A,
                              "base_ref": "main", "registered_by": OWNER}
        key = tasks.task_key(rec["contribution_id"], 0, 3, "upstream_revision")
        out = tick(rec, observe=False, evidence=self.evidence,
                   queue={key: "completed"})
        self.check(out)
        self.assertEqual(kinds(out), ["request_upstream_revision", "allocate_task_retry"])
        new = final(out, rec)
        self.assertEqual((engine.state_key(new), new["paused"], new["revision"]),
                         ("upstream_review.agent_running", False, 4))
        self.assertEqual(submitted(out), ["example--proj/12@g0.r4:upstream_revision"])


class TestRefreshKeepsFeedback(unittest.TestCase):
    """Both refresh verbs keep the pending feedback; the planning that
    follows carries none, and only patch and revision task carry it."""

    def assert_planning_follows(self, refreshed):
        self.assertEqual(engine.state_key(refreshed), "queued.idle")
        self.assertEqual(refreshed["pending_feedback_evidence_ids"], ["review-1"])
        out = tick(refreshed, observe=False, now=T + timedelta(minutes=10))
        self.assertEqual(kinds(out), ["begin_provisioning"])
        begun = final(out, refreshed)
        self.assertEqual(engine.state_key(begun), "queued.provisioning")
        # The provisioning pass finds the fork the record names, and the
        # reconciler reads it back: planning is due and its task allocated.
        fork = begun["fork"]
        outcome = {"contribution_id": begun["contribution_id"], "revision": begun["revision"],
                   "base_sha": begun["upstream"]["base_sha"], "status": "provisioned",
                   "failure": None,
                   "read": {"repository_id": fork["repository_id"], "name": fork["name"],
                            "parent_id": begun["upstream"]["repository_id"],
                            "head_sha": fork["head_sha"]}}
        out = tick(begun, observe=False, now=T + timedelta(minutes=20), provision=outcome)
        self.assertEqual(kinds(out), ["provision_fork", "dispatch_planning"])
        after = final(out, begun)
        self.assertEqual(after["fork"], fork)
        self.assertEqual(after["active_task"]["task"], "planning")
        self.assertEqual(after["active_task"].get("feedback_evidence_ids") or [], [])
        self.assertEqual(after["pending_feedback_evidence_ids"], ["review-1"])
        self.assertNotIn("processing_errors", out.report)

    def test_spent_failed_tasks_wait_for_a_human_and_plan_nothing(self):
        limit = lifecycle.budget_limit("failed_tasks", POLICY)
        due = record("fix_needed", pending_feedback_evidence_ids=["review-1"],
                     budget=dict(contribution()["budget"], failed_tasks=limit))
        out = tick(due, observe=False)
        self.assertEqual(kinds(out), ["exhaust_failed_tasks"])
        waiting = final(out, due)
        self.assertEqual(engine.state_key(waiting), "development.waiting_human")
        self.assertEqual((waiting["pending_human_action"]["kind"],
                          waiting["pending_human_action"]["counter"]),
                         ("repair_budget_exhausted", "failed_tasks"))
        self.assertIsNone(waiting["refresh"])
        self.assertEqual(waiting["pending_feedback_evidence_ids"], ["review-1"])
        schemas.validate("contribution", waiting)
        # Nothing follows on its own: no planning, no task.
        again = tick(waiting, observe=False, now=T + timedelta(minutes=10))
        self.assertEqual([k for k in kinds(again) if k != "record_reminder"], [])
        # The resume starts exactly the named counter again and a task is due.
        resumed = apply_command(waiting, commands.parse(
            f"/upstreaming resume revision={waiting['revision']} reason=try"))
        self.assertTrue(resumed.accepted, resumed.reason)
        self.assertEqual(resumed.event["kind"], "resume_development")
        self.assertEqual(engine.state_key(resumed.record), "development.fix_needed")
        self.assertEqual(resumed.record["budget"]["failed_tasks"], 0)
        self.assertEqual(resumed.event["details"]["restarted"]["counter"], "failed_tasks")
        self.assertIsNone(resumed.record["refresh"])
        # The resume starts no other counter again.
        self.assertEqual(resumed.record["budget"]["attempts_used"],
                         waiting["budget"]["attempts_used"])
        self.assertEqual(resumed.record["budget"]["reruns"], waiting["budget"]["reruns"])
        # `/upstreaming refresh` from the wait is the one way to plan again.
        refreshed = apply_command(waiting, commands.parse(
            f'/upstreaming refresh revision={waiting["revision"]} reason="again"'))
        self.assertTrue(refreshed.accepted, refreshed.reason)
        self.assertEqual(refreshed.event["kind"], "refresh_planning")
        self.assert_planning_follows(refreshed.record)

    def test_refresh_planning_then_planning(self):
        waiting = record(pending_feedback_evidence_ids=["review-1"])
        out = apply_command(waiting, commands.parse(
            f'/upstreaming refresh revision={waiting["revision"]} reason="again"'))
        self.assertTrue(out.accepted, out.reason)
        self.assertEqual(out.event["kind"], "refresh_planning")
        self.assert_planning_follows(out.record)

    def test_patch_task_carries_the_pending_feedback(self):
        due = record("fix_needed", pending_feedback_evidence_ids=["review-1"])
        out = tick(due, observe=False)
        self.assertEqual(kinds(out), ["request_patch"])
        self.assertEqual(final(out, due)["active_task"]["feedback_evidence_ids"], ["review-1"])


class TestNoLegacyDevelopmentWrites(unittest.TestCase):
    def test_development_has_no_legacy_state_or_write_site(self):
        for verb in ("record_pushed_patch", "reject_patch_proposal", "discard_stale_patch",
                     "reject_pushed_patch", "exhaust_failed_tasks",
                     "record_ci_failure", "record_pr_mismatch",
                     "record_actionable_review", "record_explanation", "record_head_change",
                     "return_for_feedback"):
            self.assertIn(verb, engine.PIPELINE_VERBS)

    def test_nomination_reads_pending_feedback_from_the_record(self):
        self.assertEqual(engine.PREDICATES["no pending actionable feedback"].kind, "record")
        rec = record(pending_feedback_evidence_ids=["review-1"])
        out = take(
            rec, "nominate_for_handoff", policy=POLICY, now=NOW, facts={"ci_passed_on_head"},
            values={"last_ci_evidence_id": "ci-1",
                    "handoff_request": {"command_id": "c", "head": SHA_A, "revision": 0}})
        self.assertFalse(out.accepted)
        self.assertIn("review-1", out.reason)

    def test_returning_for_feedback_reads_pending_feedback_from_the_record(self):
        self.assertEqual(engine.PREDICATES[lifecycle.FEEDBACK_OR_UNMET].kind, "record")
        self.assertEqual(engine.PREDICATES[lifecycle.NO_PENDING_FEEDBACK].kind, "record")
        rec = record(pending_feedback_evidence_ids=[])
        out = take(
            rec, "return_for_feedback", policy=POLICY, now=NOW, facts={"ci_passed_on_head"},
            values={"last_ci_evidence_id": "ci-1", "pending_feedback_evidence_ids": []})
        self.assertFalse(out.accepted)
        self.assertIn("no actionable feedback is pending", out.reason)
        out = take(
            dict(rec, pending_feedback_evidence_ids=["review-1"]), "return_for_feedback",
            policy=POLICY, now=NOW, facts={"ci_passed_on_head"},
            values={"last_ci_evidence_id": "ci-1", "pending_feedback_evidence_ids": ["review-1"]})
        self.assertTrue(out.accepted, out.reason)
        self.assertEqual((engine.state_key(out.record), out.record["revision"],
                          out.record["last_ci_evidence_id"],
                          out.record["pending_feedback_evidence_ids"]),
                         ("development.fix_needed", rec["revision"] + 1, "ci-1", ["review-1"]))

    def test_the_selection_requests_no_task_outside_the_table(self):
        legacy = record("idle")
        res = controller.tick(contributions={"c": legacy}, consumed={},
                              policy=POLICY,
                              inputs=controller.Inputs(now=T))
        self.assertEqual((res.requested_effects, res.staged), ([], []))


class TestLedger(unittest.TestCase):
    def test_a_development_pr_mismatch_is_quoted(self):
        from pipeline import status_ledger
        rec = record()
        out = tick(rec, pull="development PR 1 does not exist")
        event = next(e for kind, e in out.staged if kind == "events")
        body = status_ledger.render(event, final(out, rec), "https://github.com/run")
        self.assertIn("development PR 1 does not exist", body)
        self.assertIn("/upstreaming resume revision=0", body)


if __name__ == "__main__":
    unittest.main()
