# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The time a run waits for a runner is never charged to a task: a dispatcher
run that started no job, and an agent or dispatcher run cancelled before any
job started, are failures of the pipeline, relaunched free and bounded like
the other failures of the pipeline."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta
from unittest import mock

import collect
import pipeline_failure
import reconcile
from tests.test_pipeline_stall_replay import (
    GRAPH,
    RUNS,
    V1,
    V2,
    at,
    dispatcher,
    recover,
)

CREATED = "2026-11-24T13:10:00Z"
# The wait for a runner passes 60 minutes after the run was created; the first
# free relaunch is due 30 minutes after that.
WAITED = at("2026-11-24T14:10:00+00:00")
FIRST = WAITED + timedelta(minutes=30)


def queued(run_id=45420000001, created=CREATED, status="queued"):
    return dispatcher(run_id, created, conclusion=None, status=status)


def stuck(run_id="45420000001", *, ended_at=WAITED, count=1, version=V1):
    return {"run_id": run_id, "pipeline": True, "job": pipeline_failure.QUEUE_JOB,
            "step": pipeline_failure.WAITING_STEP, "version": version, "count": count,
            "ended_at": ended_at.isoformat()}


def jobs_waiting():
    return [{"name": "activation", "status": "queued", "conclusion": None, "steps": [],
             "runner_id": None, "runner_name": None},
            {"name": "agent", "status": "queued", "conclusion": None, "steps": []}]


def jobs_ran():
    return [{"name": "activation", "status": "completed", "conclusion": "success",
             "runner_id": 7, "steps": [{"name": "Set up job", "conclusion": "success"}]},
            {"name": "agent", "status": "completed", "conclusion": "cancelled",
             "steps": [{"name": "Execute Pi CLI", "conclusion": "cancelled"}]}]


class TestClassify(unittest.TestCase):
    RUN = {"status": "completed", "conclusion": "cancelled", "head_sha": "a" * 40,
           "updated_at": "2026-11-24T14:00:00Z", "path": ".github/workflows/worker.lock.yml"}

    def test_a_run_cancelled_before_any_job_started_is_a_failure_of_the_pipeline(self):
        for jobs in ([], jobs_waiting()):
            found = pipeline_failure.classify(self.RUN, jobs)
            self.assertEqual((found["job"], found["step"], found["ended_at"]),
                             (pipeline_failure.QUEUE_JOB, pipeline_failure.CANCELLED_QUEUED_STEP,
                              "2026-11-24T14:00:00Z"))

    def test_a_run_cancelled_after_a_job_started_is_the_tasks(self):
        self.assertIsNone(pipeline_failure.classify(self.RUN, jobs_ran()))
        self.assertIsNone(pipeline_failure.classify(
            self.RUN, [{"name": "agent", "status": "in_progress", "steps": []}]))

    def test_a_run_that_waits_has_started_nothing_until_a_job_has_a_runner(self):
        run = {"status": "queued", "head_sha": "a" * 40}
        found = pipeline_failure.classify_unstarted(run, jobs_waiting(), "t")
        self.assertEqual((found["job"], found["ended_at"]), (pipeline_failure.QUEUE_JOB, "t"))
        self.assertIsNone(pipeline_failure.classify_unstarted(run, jobs_ran(), "t"))
        self.assertIsNone(pipeline_failure.classify_unstarted(
            dict(run, status="completed"), jobs_waiting(), "t"))


class TestClassifyBeyondCancelled(unittest.TestCase):
    RUN = {"status": "completed", "head_sha": "a" * 40, "updated_at": "2026-11-25T13:10:00Z",
           "path": ".github/workflows/dispatcher.lock.yml"}

    def test_a_run_that_ended_with_no_job_started_is_the_runner_queues_whatever_it_says(self):
        """GitHub ends a run it queued for 24 hours with `failure`."""
        for conclusion in ("failure", "timed_out", "startup_failure", "cancelled"):
            with self.subTest(conclusion):
                found = pipeline_failure.classify(dict(self.RUN, conclusion=conclusion),
                                                  jobs_waiting())
                self.assertEqual(found["job"], pipeline_failure.QUEUE_JOB)
        for conclusion in ("success", "skipped", "neutral"):
            self.assertIsNone(pipeline_failure.classify(dict(self.RUN, conclusion=conclusion),
                                                        jobs_waiting()))
        # With a job that ran, a failure is read as before.
        self.assertIsNone(pipeline_failure.classify(dict(self.RUN, conclusion="timed_out"),
                                                    jobs_ran()))

    def test_a_dispatcher_that_failed_in_safe_outputs_is_the_dispatch_paths(self):
        jobs = jobs_ran() + [{"name": "safe_outputs", "conclusion": "failure", "runner_id": 3,
                              "steps": [{"name": "Process Safe Outputs", "conclusion": "failure"}]}]
        jobs[1]["conclusion"] = "success"
        found = pipeline_failure.classify(dict(self.RUN, conclusion="failure"), jobs)
        self.assertEqual((found["job"], found["step"]),
                         (pipeline_failure.DISPATCH_JOB, "Process Safe Outputs"))
        # The workers' safe_outputs is the task's own business.
        worker = dict(self.RUN, conclusion="failure",
                      path=".github/workflows/worker.lock.yml")
        self.assertIsNone(pipeline_failure.classify(worker, jobs))
        # A dispatcher whose agent failed is still read as an agent failure.
        failed_agent = [dict(jobs_ran()[1], conclusion="failure",
                             steps=[{"name": "Execute Pi CLI", "conclusion": "failure"}]), jobs[2]]
        self.assertIsNone(pipeline_failure.classify(dict(self.RUN, conclusion="failure"),
                                                    failed_agent))


class TestRead(unittest.TestCase):
    def api(self, run, jobs):
        api = mock.Mock()
        api.get.return_value = run
        api.paginate.return_value = jobs
        return api

    def test_a_cancelled_run_is_read_for_the_jobs_that_started(self):
        run = {"status": "completed", "conclusion": "cancelled", "head_sha": "a" * 40,
               "updated_at": "t", "run_attempt": 1}
        found = collect.agent_run_failure(self.api(run, jobs_waiting()), "1")
        self.assertEqual(found["job"], pipeline_failure.QUEUE_JOB)
        self.assertIsNone(collect.agent_run_failure(self.api(run, jobs_ran()), "1"))

    def test_a_run_that_waits_is_read_only_when_asked_with_a_time(self):
        run = {"status": "queued", "head_sha": "a" * 40, "run_attempt": 1}
        api = self.api(run, jobs_waiting())
        self.assertIsNone(collect.agent_run_failure(api, "1"))
        found = collect.agent_run_failure(api, "1", unstarted_since="2026-11-24T14:10:00+00:00")
        self.assertEqual((found["job"], found["ended_at"]),
                         (pipeline_failure.QUEUE_JOB, "2026-11-24T14:10:00+00:00"))
        self.assertIsNone(collect.agent_run_failure(self.api(run, jobs_ran()), "1",
                                                    unstarted_since="t"))


class TestReadings(unittest.TestCase):
    def test_a_dispatcher_run_that_waited_past_the_bound_is_read_with_its_time(self):
        record = {"active_task": {"dedupe_key": "a--b/1@g0.r0:planning"}}
        runs = [queued(2, "2026-11-24T13:10:00Z"), queued(1, "2026-11-24T12:00:00Z"),
                queued(3, "2026-11-24T14:30:00Z")]
        calls = []

        def read(_api, run_id, **kwargs):
            calls.append((run_id, kwargs.get("unstarted_since")))
            return {"pipeline": True, "job": pipeline_failure.QUEUE_JOB, "step": "s",
                    "head_sha": "d" * 40, "ended_at": kwargs.get("unstarted_since")}

        with mock.patch.object(collect, "agent_run_failure", side_effect=read), \
                mock.patch.object(collect, "pipeline_version_at", return_value=V1):
            got = reconcile.pipeline_failure_readings(
                None, {"c": record}, {}, {}, {}, runs, at("2026-11-24T14:40:00+00:00"))
        # Run 3 is young: it is in flight, neither read nor failed.
        self.assertEqual(calls, [("2", "2026-11-24T14:10:00+00:00"),
                                 ("1", "2026-11-24T13:00:00+00:00")])
        self.assertEqual(got["2"]["count"], 2)
        self.assertEqual(got["2"]["ended_at"], "2026-11-24T14:10:00+00:00")
        self.assertIn("1", got)       # the older queued run is no charge either
        self.assertNotIn("3", got)


class TestRealReader(unittest.TestCase):
    def test_runs_cancelled_before_a_run_that_succeeded_are_still_not_charged(self):
        """Two dispatcher runs were cancelled before any job started, a later
        run succeeded without claiming the task: the reader still names the
        two, so they are not counted as lost dispatches."""
        runs = RUNS + [dispatcher(45420000001, "2026-11-24T13:10:00Z", conclusion="cancelled"),
                       dispatcher(45420000002, "2026-11-24T13:12:00Z", conclusion="cancelled"),
                       dispatcher(45420000003, "2026-11-24T14:50:00Z")]

        def read(_api, run_id, **kwargs):
            if run_id in ("45420000001", "45420000002"):
                return {"pipeline": True, "job": pipeline_failure.QUEUE_JOB, "step": "s",
                        "head_sha": "d" * 40, "ended_at": "2026-11-24T13:40:00+00:00"}
            return None

        record = {"active_task": {"dedupe_key": "a--b/1@g0.r0:planning"}}
        with mock.patch.object(collect, "agent_run_failure", side_effect=read), \
                mock.patch.object(collect, "pipeline_version_at", return_value=V1):
            got = reconcile.pipeline_failure_readings(
                None, {"c": record}, {}, {}, {}, runs, at("2026-11-24T15:00:00+00:00"))
        self.assertEqual(sorted(got), ["45420000001", "45420000002"])
        _r, staged, report = recover("2026-11-24T15:00:00+00:00", state=None, failures=got,
                                     runs=runs)
        self.assertEqual([e["kind"] for k, e in staged if k == "events"], ["retry_dispatch"])
        self.assertIn("dispatch attempt 3 of 3", report[0]["decision"])
        # Without the readings the same runs spend the budget.
        _r, staged, _ = recover("2026-11-24T15:00:00+00:00", state=None, failures={}, runs=runs)
        self.assertEqual([e["kind"] for k, e in staged if k == "events"], ["exhaust_recovery"])


class TestRecovery(unittest.TestCase):
    def test_a_dispatcher_run_queued_for_ninety_minutes_charges_nothing(self):
        # The last Claim of the task did not fail for the pipeline.
        failures = {"45420000001": stuck(), GRAPH: {"run_id": "5", "pipeline": False}}
        for state in ("available", None):
            with self.subTest(state=state):
                # Past the wait of 60 minutes but before the backoff: held.
                relaunch, staged, report = recover(
                    "2026-11-24T14:20:00+00:00", state=state, failures=failures,
                    runs=RUNS + [queued()])
                self.assertEqual((relaunch, staged), ([], []))
                self.assertTrue(report[0]["decision"].startswith("held: dispatcher run 45420000001"))
                self.assertIn("alert", report[0])
                # The backoff passed: launched again free.
                relaunch, staged, report = recover(
                    FIRST.isoformat(), state=state, failures=failures, runs=RUNS + [queued()])
                self.assertEqual((len(relaunch), staged), (1, []))
                # The code changed: launched again at once.
                relaunch, staged, _ = recover(
                    "2026-11-24T14:20:00+00:00", state=state, failures=failures, pipeline=V2,
                    runs=RUNS + [queued()])
                self.assertEqual((len(relaunch), staged), (1, []))

    def test_before_the_bound_the_run_is_waited_for(self):
        _r, staged, report = recover("2026-11-24T14:09:00+00:00", state=None,
                                     runs=RUNS + [queued()], failures={})
        self.assertEqual((staged, report[0]["decision"]), ([], "dispatcher running"))

    def test_a_run_that_started_and_never_ended_is_charged_as_before(self):
        started = {"run_id": "45420000001", "pipeline": False}
        _r, staged, _report = recover("2026-11-24T14:20:00+00:00", state=None,
                                      failures={"45420000001": started}, runs=RUNS + [queued()])
        self.assertEqual([e["kind"] for k, e in staged if k == "events"], ["retry_dispatch"])

    def test_the_run_is_not_decided_while_it_has_not_been_read(self):
        relaunch, staged, report = recover("2026-11-24T14:20:00+00:00", state=None,
                                           failures={}, runs=RUNS + [queued()])
        self.assertEqual((relaunch, staged), ([], []))
        self.assertIn("was not read", report[0]["decision"])

    def test_the_free_relaunches_are_bounded_then_the_task_is_held(self):
        # Three runs in a row waited for a runner: the three free relaunches
        # are spent, and a fourth waits for a change of the code.
        failures = {"45420000003": stuck("45420000003", count=4),
                    "45420000002": stuck("45420000002"), "45420000001": stuck()}
        runs = RUNS + [queued(45420000001, "2026-11-24T13:10:00Z"),
                       queued(45420000002, "2026-11-24T13:12:00Z"),
                       queued(45420000003, "2026-11-24T13:14:00Z")]
        relaunch, staged, report = recover("2026-11-25T00:00:00+00:00", state=None,
                                           failures=failures, runs=runs)
        self.assertEqual((relaunch, staged), ([], []))
        self.assertIn("free relaunches at this version are spent", report[0]["decision"])
        relaunch, _staged, _ = recover("2026-11-25T00:00:00+00:00", state=None,
                                       failures=failures, runs=runs, pipeline=V2)
        self.assertEqual(len(relaunch), 1)

    def test_runs_that_never_started_are_not_counted_against_a_later_lost_dispatch(self):
        """Two runs waited for a runner, then a third ended with the task
        unclaimed: one lost dispatch, not three."""
        failures = {"45420000001": stuck(), "45420000002": stuck("45420000002")}
        runs = RUNS + [queued(45420000001, "2026-11-24T13:10:00Z"),
                       queued(45420000002, "2026-11-24T13:12:00Z"),
                       dispatcher(45420000003, "2026-11-24T14:50:00Z")]
        _relaunch, staged, report = recover("2026-11-24T15:00:00+00:00", state=None,
                                            failures=failures, runs=runs)
        self.assertEqual([e["kind"] for k, e in staged if k == "events"], ["retry_dispatch"])
        # The run that submitted the task and the run that ended count, the two
        # that waited for a runner do not.
        self.assertIn("dispatch attempt 3 of 3", report[0]["decision"])
        _r, staged, _report = recover("2026-11-24T15:00:00+00:00", state=None, failures={},
                                      runs=runs)
        # Counted, they would have spent the budget: the control without readings.
        self.assertEqual([e["kind"] for k, e in staged if k == "events"], ["exhaust_recovery"])

    def test_a_dispatcher_run_cancelled_before_any_job_started_is_not_charged(self):
        cancelled = dispatcher(45420000001, CREATED, conclusion="cancelled")
        reading = dict(stuck(), step=pipeline_failure.CANCELLED_QUEUED_STEP,
                       ended_at="2026-11-24T13:40:00+00:00")
        relaunch, staged, report = recover("2026-11-24T13:50:00+00:00", state=None,
                                           failures={"45420000001": reading},
                                           runs=RUNS + [cancelled])
        self.assertEqual((relaunch, staged), ([], []))
        self.assertTrue(report[0]["decision"].startswith("held: dispatcher run"))
        relaunch, staged, _ = recover("2026-11-24T14:11:00+00:00", state=None,
                                      failures={"45420000001": reading},
                                      runs=RUNS + [cancelled])
        self.assertEqual((len(relaunch), staged), (1, []))
        # One cancelled after a job started is charged, as before.
        _r, staged, _ = recover("2026-11-24T13:50:00+00:00", state=None,
                                failures={"45420000001": {"run_id": "45420000001",
                                                          "pipeline": False}},
                                runs=RUNS + [cancelled])
        self.assertEqual([e["kind"] for k, e in staged if k == "events"], ["retry_dispatch"])

    def test_a_worker_run_cancelled_before_any_job_started_reallocates_free(self):
        from tests.test_pipeline_stall_replay import FAILED
        reading = dict(FAILED, job=pipeline_failure.QUEUE_JOB,
                       step=pipeline_failure.CANCELLED_QUEUED_STEP)
        relaunch, staged, report = recover("2026-11-24T13:01:00+00:00", state="cancelled",
                                           failures={GRAPH: reading})
        self.assertEqual((relaunch, staged), ([], []))
        self.assertTrue(report[0]["decision"].startswith("held: worker run"))
        _relaunch, staged, _report = recover(
            (datetime.fromisoformat("2026-11-24T12:54:51+00:00") + timedelta(minutes=31)).isoformat(),
            state="cancelled", failures={GRAPH: reading})
        self.assertEqual([e["kind"] for k, e in staged if k == "events"],
                         ["reallocate_after_pipeline_failure"])


if __name__ == "__main__":
    unittest.main()
