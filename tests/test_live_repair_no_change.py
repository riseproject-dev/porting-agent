# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Live closeio--ciso8601/1 repair loop on green exact-head CI (plan 3.4, 8.6, 12.3, 14.1).

Fixtures are the exact live shapes:

* ``task.json`` .. ``worker-gate.json``: the ``porting-publication`` artifact
  14750552358 of worker run 45010139289 (development_repair at revision 5),
  whose valid ``no_change`` proposal the worker gate misclassified as a
  validation rejection;
* ``contribution-withdrawn-r5.json``: state at e96fae5, after the r5 repair
  was withdrawn although its task was claimed and its worker was running;
* ``contribution-r6.json``: state at 9a6c7d6, after the late r5 Result bumped
  the revision and requested the r6 repair whose task is claimed by worker run
  45013412209.
"""

import copy
import json
import shutil
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

import capacity
import commands
import controller
import engine
import reconcile
import tasks
import worker_gate
import worker_recovery
from tests import helpers
from tests.helpers import apply_command, policy, runner_loss
from tests.test_observation import TestExactHeadCiReconciliation

ROOT = Path(__file__).parents[1]
FIXTURE = ROOT / "tests/fixtures/worker-no-change-rejected"
PUBLICATION_FILES = ("assignment.json", "task.json", "result.json", "outcome.json",
                     "proposal.json", "record.json", "worker-gate.json")
R5_RUN, R5_ARTIFACT = "45010139289", 14750552358
R6_RUN = "45013412209"
HEAD = "b29a8f49374004d650cf312e9c31848953e5ae60"
CI_EVIDENCE = "ci-1467208233-45008094068-1"
R5_KEY = "closeio--ciso8601/1@5:development_repair"
R6_KEY = "closeio--ciso8601/1@6:development_repair"
REASONS = {
    "rehearsal-closeio--ciso8601--1-r3-44982902579": {
        "kind": "rehearsal", "evidence_id": "rehearsal-closeio--ciso8601--1-r3-44982902579"},
    "plan-closeio--ciso8601--1-r2": {
        "kind": "plan", "evidence_id": "plan-closeio--ciso8601--1-r2"},
}
DISPATCHERS = [
    {"id": 45009921961, "created_at": "2026-11-22T09:55:57Z", "status": "completed"},
    {"id": 45013187668, "created_at": "2026-11-22T10:35:26Z", "status": "completed"},
]


def load(name):
    """A fixture; a record of it develops on `riscv64-dev` and upstreams from
    `riscv64`, like every record provisioned before per-contribution
    branches (the fixture predates the branch split)."""
    value = json.loads((FIXTURE / name).read_text())
    if isinstance(value, dict) and isinstance(value.get("fork"), dict):
        value["fork"]["head_ref"] = "riscv64-dev"
        value["fork"]["upstream_ref"] = "riscv64"
        value["fork"]["base_ref"] = value["upstream"]["base_ref"]
        # The fixture is a record as committed before the task rename.
        value = engine.with_current_names(value)[0]
    return value


def publication_dir(temporary, run_id, mutate=None):
    directory = Path(temporary) / run_id
    directory.mkdir(parents=True)
    for name in PUBLICATION_FILES:
        shutil.copy(FIXTURE / name, directory / name)
    if mutate:
        files = {name: json.loads((directory / name).read_text()) for name in PUBLICATION_FILES}
        mutate(files)
        for name, value in files.items():
            (directory / name).write_text(json.dumps(value))
    return directory


def as_r6_result(files):
    """The same no_change answer, delivered for the claimed r6 a task."""
    files["task.json"]["revision"] = 6
    # The recorded payload predates the task identity in the payload; the
    # replay stands for the same task under the current identity.
    files["task.json"].update(generation=0, dedupe_key=R6_KEY)
    files["proposal.json"]["expected_revision"] = 6
    files["result.json"]["run_id"] = R6_RUN
    files["record.json"] = load("contribution-r6.json")


def collected(temporary, artifact_ids):
    for run_id, artifact_id in artifact_ids.items():
        (Path(temporary) / run_id / "artifact-id").write_text(str(artifact_id))
    return reconcile._publication_outcomes(temporary)


def tick(record, *, publications=(), queue_works=None, runs=None, now="2026-11-22T10:50:00+00:00"):
    observed = TestExactHeadCiReconciliation.snapshot(pending=False)
    with mock.patch("observe_ci.collect.branch_head", return_value={"head": HEAD}), \
         mock.patch("observe_ci.collect.development_review_feedback", return_value=None), \
         mock.patch("observe_ci.collect.ci_snapshot", return_value=observed), \
         mock.patch("observe_ci.collect.classify_runner_loss", side_effect=runner_loss()):
        return reconcile.tick(
            helpers.NoReadApi(), reconcile.Snapshot(
                {"c": copy.deepcopy(record)}, {}, {}, {},
                dict(REASONS) | (helpers.committed_history(record)
                                 if (record.get("active_task") or {}).get("generation") is not None
                                 else {})),
            policy=policy(read_only=False),
            now=datetime.fromisoformat(now), publications=list(publications),
            pressure=capacity.Pressure(ok=True), issues=[], comments=[],
            dispatcher_runs=runs, queue_works=queue_works,
            work_results=helpers.completed_results(queue_works))


def final(output, original):
    records = [item for kind, item in output.staged if kind == "contributions"]
    return records[-1] if records else original


def events(output):
    return [item["kind"] for kind, item in output.staged if kind == "events"]


class TestNoChangeIsPreserved(unittest.TestCase):
    """Plan 8.6: a valid exact-task no_change Result is not a validation failure."""

    def test_live_no_change_proposal_passes_the_worker_gate(self):
        report = worker_gate.validate(load("task.json"), load("proposal.json"),
                                      FIXTURE / "patches.mbox")
        self.assertEqual((report["status"], report["failure_class"]), ("accepted", None))
        self.assertEqual(report["changed_files"], [])
        # The live artifact recorded the old misclassification.
        self.assertEqual((load("worker-gate.json")["status"], load("outcome.json")["status"]),
                         ("blocked", "rejected"))

    def test_no_change_must_not_carry_a_write_operation(self):
        proposal = dict(load("proposal.json"), operation="append")
        with self.assertRaisesRegex(worker_gate.WorkerGateError, "operation none"):
            worker_gate.validate(load("task.json"), proposal, FIXTURE / "patches.mbox")

    def test_misclassified_live_artifact_is_normalized_by_trusted_recovery(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = publication_dir(temporary, R5_RUN)
            outcome = worker_recovery.normalize(directory, R5_RUN)
            self.assertEqual((outcome["status"], outcome["failure_class"], outcome["stage"]),
                             ("no_change", None, "preflight"))
            self.assertEqual(json.loads((directory / "outcome.json").read_text()), outcome)
            self.assertTrue((directory / "recovered-worker-no-change").is_file())

    def test_genuine_rejections_are_not_reclassified(self):
        def unacknowledged(files):
            files["proposal.json"]["reason_ids"] = ["plan-closeio--ciso8601--1-r2"]

        def blocked(files):
            files["proposal.json"]["outcome"] = "blocked"

        def other_head(files):
            files["proposal.json"]["expected_head"] = "c" * 40

        for mutate in (unacknowledged, blocked, other_head):
            with self.subTest(mutate=mutate.__name__), tempfile.TemporaryDirectory() as temporary:
                directory = publication_dir(temporary, R5_RUN, mutate)
                outcome = worker_recovery.normalize(directory, R5_RUN)
                self.assertEqual((outcome["status"], outcome["failure_class"]),
                                 ("rejected", "validation"))
                self.assertFalse((directory / "recovered-worker-no-change").exists())


class TestLiveWithdrawalNeedsQueueProof(unittest.TestCase):
    """Run 45012008778 withdrew r5 although its task was claimed (plan 12.3)."""

    def r5_requested(self):
        record = load("contribution-withdrawn-r5.json")
        r6 = load("contribution-r6.json")
        record.update(activity="agent_running", active_task=dict(
            r6["active_task"], dedupe_key=R5_KEY, revision=5,
            requested_at="2026-11-22T09:55:37.891318+00:00",
            deadline_at="2026-11-22T15:55:37.891318+00:00"))
        return record

    def test_claimed_task_with_null_dispatched_run_id_is_not_withdrawn(self):
        record = self.r5_requested()
        self.assertIsNone(record["active_task"]["dispatched_run_id"])
        output = tick(record, queue_works={tasks.graph_id(R5_KEY): "claimed"}, runs=DISPATCHERS,
                      now="2026-11-22T10:21:30+00:00")
        result = final(output, record)
        self.assertEqual((result["phase"], result["activity"]), ("development", "agent_running"))
        self.assertEqual(result["active_task"]["dedupe_key"], R5_KEY)
        # `development.agent_running` has no observation row: green CI on the
        # head neither withdraws the task nor nominates it.
        self.assertEqual(output.report["observation"][0]["note"],
                         "development.agent_running has no observation row")
        self.assertEqual(events(output), [])
        self.assertEqual(output.report["requested_effects"], [])

    def test_unknown_queue_or_running_dispatcher_is_not_proof(self):
        record = self.r5_requested()
        running = DISPATCHERS[:1] + [dict(DISPATCHERS[0], id=1, status="in_progress")]
        for queue_works, runs in ((None, DISPATCHERS), ({}, None), ({}, running)):
            with self.subTest(queue=queue_works, runs=runs):
                output = tick(record, queue_works=queue_works, runs=runs,
                              now="2026-11-22T10:21:30+00:00")
                self.assertEqual(final(output, record)["active_task"]["dedupe_key"], R5_KEY)
                self.assertEqual(events(output), [])

    def test_task_absent_from_queue_is_dispatched_again_by_the_table(self):
        """A dispatcher run that ended with the task absent from the queue
        takes `retry_dispatch`: the same task is dispatched again."""
        record = self.r5_requested()
        output = tick(record, queue_works={}, runs=DISPATCHERS[:1],
                      now="2026-11-22T10:21:30+00:00")
        result = final(output, record)
        self.assertEqual((result["phase"], result["activity"]), ("development", "agent_running"))
        self.assertEqual(result["active_task"]["dedupe_key"], R5_KEY)
        self.assertEqual(result["active_task"]["dispatched_run_id"], str(DISPATCHERS[0]["id"]))
        self.assertEqual(events(output), ["retry_dispatch"])
        self.assertEqual(output.report["dispatch_relaunch"],
                         [{"type": "relaunch_dispatcher", "contribution_id": record["contribution_id"]}])
        # The decided run is not decided again in a later tick.
        again = tick(result, queue_works={}, runs=DISPATCHERS[:1],
                     now="2026-11-22T10:22:30+00:00")
        self.assertEqual(events(again), [])


class TestLateResultOfWithdrawnWork(unittest.TestCase):
    """c338f21 folded the late r5 Result into the withdrawn state (plan 8.6)."""

    def test_late_rejection_answers_no_request_and_pending_feedback_gets_repair_task(self):
        record = load("contribution-withdrawn-r5.json")
        self.assertEqual((record["revision"], record["activity"], record["active_task"]),
                         (5, "waiting_ci", None))
        with tempfile.TemporaryDirectory() as temporary:
            publication_dir(temporary, R5_RUN)
            # As delivered: the controller of that time had no no_change recovery.
            publications = collected(temporary, {R5_RUN: R5_ARTIFACT})
        self.assertEqual(publications[0]["status"], "rejected")
        output = tick(record, publications=publications, queue_works={}, runs=DISPATCHERS)
        result = final(output, record)
        self.assertEqual(output.report["publications"],
                         [{"contribution": "closeio--ciso8601/1",
                           "ignored": "late Result: development.waiting_ci has no row that folds a Result"}])
        self.assertEqual([e["kind"] for k, e in output.staged if k == "events"][:1],
                         ["record_late_effect"])
        self.assertIn(R5_ARTIFACT, result["processed_publications"])
        # `return_for_feedback` bumps the revision (it records the pending
        # feedback, merged with the series requirements).
        self.assertEqual(result["revision"], 6)
        # Green CI does not nominate while actionable feedback is pending: the
        # rehearsal evidence the code before the table recorded as pending
        # feedback makes a task due again (`return_for_feedback`), and the
        # repair that carries it is requested. The late Result answers none.
        self.assertEqual([e["kind"] for k, e in output.staged if k == "events"],
                         ["record_late_effect", "return_for_feedback", "request_patch"])
        self.assertEqual((result["phase"], result["activity"]), ("development", "agent_running"))
        feedback = record["pending_feedback_evidence_ids"]
        self.assertEqual(result["active_task"]["feedback_evidence_ids"], feedback)
        self.assertNotEqual(result["active_task"]["dedupe_key"], R5_KEY)
        self.assertEqual([e["feedback_evidence_ids"] for e in output.report["requested_effects"]],
                         [feedback])


class TestLiveR6SelfHeals(unittest.TestCase):
    """From the 9a6c7d6 state: r6 is claimed and running; nothing is rewritten."""

    QUEUE = {tasks.graph_id(R5_KEY): "completed", tasks.graph_id(R6_KEY): "claimed"}
    RUNS = DISPATCHERS

    def test_while_r6_runs_nothing_is_observed(self):
        record = load("contribution-r6.json")
        output = tick(record, queue_works=self.QUEUE, runs=self.RUNS)
        result = final(output, record)
        self.assertEqual((result["revision"], result["activity"]), (6, "agent_running"))
        self.assertEqual(result["active_task"], record["active_task"])
        self.assertEqual(result["last_ci_evidence_id"], record["last_ci_evidence_id"])
        self.assertEqual(output.report["requested_effects"], [])
        self.assertEqual(output.report["dispatch_relaunch"], [])
        self.assertEqual(events(output), [])

    def test_processed_r5_artifact_stays_processed_after_normalization(self):
        record = load("contribution-r6.json")
        with tempfile.TemporaryDirectory() as temporary:
            worker_recovery.normalize(publication_dir(temporary, R5_RUN), R5_RUN)
            publications = collected(temporary, {R5_RUN: R5_ARTIFACT})
        self.assertEqual(publications[0]["status"], "no_change")
        output = tick(record, publications=publications, queue_works=self.QUEUE, runs=self.RUNS)
        self.assertEqual(output.report["publications"], [])
        result = final(output, record)
        self.assertEqual((result["revision"], result["active_task"]), (6, record["active_task"]))

    def test_r6_no_change_result_reruns_ci_and_green_ci_nominates_without_new_task(self):
        """The repair worker reports a failure not caused by the patch, and
        the r6 a task carries no feedback (`active_task.feedback_evidence_ids`
        is unset; its `reason_ids` are not feedback), so `request_ci_rerun`
        applies within `flaky_reruns`. The r6 worker ran trusted code from
        before the trusted rerun: its Result carries no rerun receipt, so it
        is a failed publication (`schedule_publish_retry`) and the
        publish-only retry performs the rerun. CI on the head passed, so the
        retry finds nothing to rerun: its Result takes `request_ci_rerun`,
        `development.waiting_ci` at the same revision, nothing charged but
        `publish_recovery` and `flaky_reruns`. CI on the head is read again
        there: while actionable feedback is pending, a task that carries it is
        due again; the contribution is nominated without a new task once no
        actionable feedback is pending."""
        record = load("contribution-r6.json")
        with tempfile.TemporaryDirectory() as temporary:
            directory = publication_dir(temporary, R6_RUN, as_r6_result)
            # The r6 worker runs trusted code from c338f21, so it delivers the
            # same misclassification; the controller's recovery normalizes it.
            self.assertEqual(json.loads((directory / "outcome.json").read_text())["status"], "rejected")
            worker_recovery.normalize(directory, R6_RUN)
            publications = collected(temporary, {R6_RUN: 14760000000})
        queue = dict(self.QUEUE, **{tasks.graph_id(R6_KEY): "completed"})
        output = tick(record, publications=publications, queue_works=queue,
                      runs=self.RUNS, now="2026-11-22T11:20:00+00:00")
        self.assertEqual(events(output), ["schedule_publish_retry"])
        held = final(output, record)
        self.assertEqual((held["activity"], held["revision"], held["active_task"]),
                         ("agent_running", 6, None))
        self.assertEqual(held["pending_publication"]["worker_run_id"], R6_RUN)
        # The publish-only retry finds nothing to rerun on the head.
        retry = dict(publications[0], stage="ci_rerun", attempt=2,
                     rerun={"status": "nothing_to_rerun", "runs": []},
                     publication_artifact_id=14760000001)

        def retried(rec):
            launched = dict(rec, pending_publication=dict(
                rec["pending_publication"], launched_at="2026-11-22T11:40:00+00:00"))
            return launched, tick(launched, publications=[retry], queue_works=queue,
                                  runs=self.RUNS, now="2026-11-22T11:45:00+00:00")

        launched, output = retried(held)
        rerun = next(item for kind, item in output.staged
                     if kind == "events" and item["kind"] == "request_ci_rerun")
        self.assertEqual(rerun["cause"], {"type": "result", "id": R6_RUN})
        self.assertFalse(rerun["revision_bumped"])
        self.assertEqual(rerun["details"]["result_status"], "no_change")
        self.assertEqual(rerun["details"]["charged"], ["flaky_reruns"])
        self.assertEqual(rerun["details"]["rerun"]["status"], "nothing_to_rerun")
        self.assertEqual(rerun["to"]["activity"], "waiting_ci")
        # Green CI on the head is read again in the same tick. The rehearsal
        # evidence that the code before the table recorded as pending
        # feedback holds the nomination, as for the late r5 Result, and makes
        # a task that carries it due again: the rerun counted in the task key
        # makes it a fresh task at the same revision.
        self.assertEqual(events(output), ["request_ci_rerun", "return_for_feedback",
                                          "request_patch"])
        self.assertEqual(output.report["observation"][0]["ci"]["state"], "passed")
        result = final(output, launched)
        self.assertEqual((result["phase"], result["activity"], result["revision"]),
                         ("development", "agent_running", 7))
        self.assertIsNone(result["pending_publication"])
        self.assertEqual(result["fork"]["head_sha"], HEAD)
        self.assertEqual(result["budget"]["reruns"], {"head_sha": HEAD, "flaky": 1, "interrupted": 0})
        self.assertEqual(result["active_task"]["feedback_evidence_ids"],
                         record["pending_feedback_evidence_ids"])
        self.assertNotEqual(result["active_task"]["dedupe_key"], R6_KEY)
        self.assertEqual(output.report["dispatch_relaunch"], [])
        # With no actionable feedback pending, green CI nominates the head:
        # no new task is requested.
        clear = dict(held, pending_feedback_evidence_ids=[])
        launched, output = retried(clear)
        self.assertEqual(events(output), ["request_ci_rerun", "nominate_for_handoff"])
        result = final(output, launched)
        self.assertEqual((result["phase"], result["activity"], result["revision"]),
                         ("handoff", "awaiting_submission", 6))
        self.assertEqual(result["last_ci_evidence_id"], CI_EVIDENCE)
        self.assertEqual(result["pending_human_action"]["kind"], "submit_upstream")
        self.assertIsNone(result["active_task"])
        self.assertEqual(output.report["requested_effects"], [])

    def test_genuine_r6_rejection_charges_no_progress_only(self):
        record = load("contribution-r6.json")
        self.assertEqual(record["budget"]["no_progress_streak"], 1)
        rejected = {"status": "rejected", "failure_class": "validation", "reason": "patch digest mismatch",
                    "stage": "worker_gate", "proposal": dict(load("proposal.json"), outcome="patch")}
        new, staged = reconcile.apply_publication(
            record, rejected, now="2026-11-22T11:20:00+00:00",
            policy=policy(read_only=False), worker_run_id=R6_RUN)
        self.assertEqual(new["revision"], 7)
        # `task_total` was charged when the task was allocated; the rejected
        # outcome charges `no_progress`, now exhausted. Its exhaustion is
        # taken where the next task is due.
        self.assertEqual(new["budget"]["attempts_used"], 1)
        self.assertEqual(new["budget"]["no_progress_streak"], 2)
        self.assertEqual(new["budget"]["clusters"], record["budget"]["clusters"])
        self.assertEqual((new["phase"], new["activity"]), ("development", "fix_needed"))
        self.assertIsNone(new["active_task"])
        self.assertEqual([item["kind"] for kind, item in staged if kind == "events"],
                         ["reject_patch_proposal"])

    def test_rejection_exhaustion_refreshes_then_parks_and_resumes_clean(self):
        record = load("contribution-r6.json")
        rejected = {"status": "rejected", "failure_class": "validation", "reason": "patch digest mismatch",
                    "stage": "worker_gate", "proposal": dict(load("proposal.json"), outcome="patch")}
        fix_needed, _staged = reconcile.apply_publication(
            record, rejected, now="2026-11-22T11:20:00+00:00",
            policy=policy(read_only=False), worker_run_id=R6_RUN)

        def select(rec):
            # Outside the canary's own recovery, which holds this record.
            rec = dict(rec, contribution_id="example--proj/12")
            res = controller.tick(contributions={"c": rec}, operations={}, consumed={},
                                  projects={}, policy=policy(), inputs=controller.Inputs(
                                      now=datetime.fromisoformat("2026-11-22T11:30:00+00:00"),
                                      pressure=capacity.Pressure(ok=True)))
            return res, [item for kind, item in res.staged if kind == "contributions"][-1]

        res, refreshed = select(fix_needed)
        self.assertEqual(res.requested_effects, [])
        self.assertEqual([e["kind"] for k, e in res.staged if k == "events"],
                         ["refresh_on_exhaustion"])
        self.assertEqual((refreshed["phase"], refreshed["activity"]), ("queued", "idle"))
        self.assertEqual(refreshed["refresh"]["from_phase"], "development")
        res, parked = select(dict(fix_needed, automatic_refresh_used=True))
        self.assertEqual(res.requested_effects, [])
        self.assertEqual((parked["phase"], parked["activity"]), ("parked", "idle"))
        self.assertIsNone(parked["active_task"])
        parked = dict(parked, contribution_id=record["contribution_id"])
        output = tick(parked, queue_works={}, runs=self.RUNS, now="2026-11-22T11:30:00+00:00")
        result = final(output, parked)
        self.assertEqual((result["phase"], result["activity"]), ("parked", "idle"))
        self.assertEqual(output.report["requested_effects"], [])
        # Plan 3.3.4 failure case 2 and 3.5: an exact-revision refresh starts
        # a clean generation at queued:idle with a fresh retry budget.
        resumed = apply_command(
            parked, commands.parse(f"/upstreaming refresh revision={parked['revision']} reason=r"),
            command_id="comment-1", actor={"login": "owner", "id": 1}, now="2026-11-22T11:40:00+00:00")
        self.assertTrue(resumed.accepted)
        out = resumed.record
        self.assertEqual((out["phase"], out["activity"]), ("queued", "idle"))
        self.assertEqual(out["generation"], parked["generation"] + 1)
        self.assertEqual(out["revision"], parked["revision"] + 1)
        self.assertEqual(out["budget"]["attempts_used"], 0)
        self.assertIsNone(out["parked_reason"])
        self.assertIsNone(out["fork"])
        self.assertIsNone(out["plan_evidence_id"])
        self.assertEqual(out["processed_publications"], parked["processed_publications"])


if __name__ == "__main__":
    unittest.main()
