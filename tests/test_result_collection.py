# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The completed run of a task is without a usable Result only once its
Result is known to be missing: the run ended (or is gone) without a
publication artifact, or its artifact was not collected within the collection
wait. While the run has not ended, or was not read, nothing is decided and
nothing is charged."""

from __future__ import annotations

import contextlib
import copy
import io
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from pipeline import collect, engine, tasks
from pipeline import lifecycle as lc
from pipeline import tick as tick_module
from tests.helpers import OWNER, SHA_A, contribution
from tests.test_task_identity import POLICY, T, requested, result

# One record in each state that holds a task, with its human wait.
STATES = (
    ("planning", "agent_running", "planning", {}),
    ("development", "agent_running", "development_repair", {"plan_evidence_id": "plan-1"}),
    ("handoff", "preparing", tasks.SUBMISSION_REWRITE, {}),
    ("upstream_review", "agent_running", "upstream_revision",
     {"upstream_pr": {"id": 9, "number": 9, "url": "https://github.com/example/proj/pull/9",
                      "head_repository_id": 2, "head_ref": "riscv64", "head_sha": SHA_A,
                      "base_ref": "main", "registered_by": OWNER}}),
)


def held(phase, activity, task, over):
    record = requested(contribution(phase=phase, generation=1, revision=5, **over), task)
    record["activity"] = activity
    record["active_task"]["launched_at"] = (T - timedelta(hours=1)).isoformat()
    return record


def graph(record):
    return record["active_task"]["dedupe_key"]


def reading(status="completed", publication=False, ended=T - timedelta(minutes=5),
            run_id="4242"):
    return {"run_id": run_id, "status": status,
            "conclusion": "success" if status == "completed" else None,
            "ended_at": ended.isoformat() if ended else None,
            "publication": publication if status == "completed" else None}


def recover(record, results=None, *, now=T, collected=frozenset(), status="completed"):
    """The recovery of the task of ``record`` whose run is listed with
    ``status``, read as ``results`` (by task id, ``collect.worker_run_result``)."""
    runs = [{"id": "4242", "name": graph(record), "status": status,
             "conclusion": "success" if status == "completed" else None,
             "created_at": (T - timedelta(minutes=50)).isoformat()}]
    readings = None if results is None else {
        key: {"result": value, "failure": None} for key, value in results.items()}
    staged, report = tick_module.task_run_recovery(
        {"c": copy.deepcopy(record)}, runs=runs, readings=readings, now=now,
        policy=POLICY, collected=collected)
    return [], staged, report


def kinds(staged):
    return [e["kind"] for kind, e in staged if kind == "events"]


class FakeApi:
    def __init__(self, run=None, artifacts=(), error=None):
        self.run, self.artifacts, self.error = run, list(artifacts), error
        self.calls: list[str] = []

    def get(self, path):
        self.calls.append(path)
        if self.error:
            raise self.error
        return self.run

    def paginate_all(self, path, **kwargs):
        if kwargs.get("report") is not None:
            kwargs["report"]["pages"] = 1
        return self.paginate(path)

    def paginate(self, path, **_kwargs):
        self.calls.append(path)
        return list(self.artifacts)


class TestWorkerRunResult(unittest.TestCase):
    RUN = {"id": 7, "status": "completed", "conclusion": "success",
           "created_at": "2026-11-23T07:00:00Z", "updated_at": "2026-11-23T08:00:00Z"}

    def test_a_run_in_progress(self):
        api = FakeApi(dict(self.RUN, status="in_progress", conclusion=None))
        got = collect.worker_run_result(api, "7")
        self.assertEqual((got["status"], got["publication"]), ("in_progress", None))
        self.assertEqual(len(api.calls), 1)

    def test_an_ended_run_with_and_without_the_artifact(self):
        for artifacts, expected in (([{"name": "porting-publication", "expired": False}], True),
                                    ([{"name": "porting-publication", "expired": True}], False),
                                    ([{"name": "other", "expired": False}], False),
                                    ([], False)):
            got = collect.worker_run_result(FakeApi(self.RUN, artifacts), "7")
            self.assertEqual(got, {"run_id": "7", "status": "completed", "conclusion": "success",
                                   "created_at": "2026-11-23T07:00:00Z",
                                   "ended_at": "2026-11-23T08:00:00Z",
                                   "publication": expected})

    def test_a_run_that_is_gone(self):
        got = collect.worker_run_result(FakeApi(error=collect.CollectError("x", status=404)), "7")
        self.assertEqual((got["status"], got["publication"]), ("gone", False))

    def test_another_failure_raises(self):
        with self.assertRaises(collect.CollectError):
            collect.worker_run_result(FakeApi(error=collect.CollectError("x", status=500)), "7")
        with self.assertRaises(collect.CollectError):
            collect.worker_run_result(FakeApi(self.RUN), "7/../x")


class TestCompletedWorkWaitsForItsResult(unittest.TestCase):

    def test_a_run_that_has_not_ended_decides_nothing(self):
        for spec in STATES:
            with self.subTest(state=spec[:2]):
                record = held(*spec)
                for results, decision in (
                        ({graph(record): reading("in_progress")},
                         "waiting for run 4242 to deliver its Result"),
                        ({}, "waiting: run 4242 of the task was not read, so a failure of the "
                             "pipeline is neither held nor released"),
                        (None, "waiting: run 4242 of the task was not read, so a failure of "
                               "the pipeline is neither held nor released")):
                    relaunch, staged, report = recover(record, results=results)
                    self.assertEqual((relaunch, staged), ([], []))
                    self.assertEqual(report[0]["decision"], decision)
                _, staged, report = recover(record, status="in_progress")
                self.assertEqual(staged, [])
                self.assertEqual(report[0]["decision"], "waiting for run 4242 (in_progress)")

    def test_a_run_that_ended_without_the_artifact_is_retried(self):
        for spec in STATES:
            with self.subTest(state=spec[:2]):
                record = held(*spec)
                relaunch, staged, _ = recover(record, results={graph(record): reading()})
                self.assertEqual(kinds(staged), ["allocate_task_retry"])
                [event] = [e for kind, e in staged if kind == "events"]
                self.assertEqual((event["details"]["worker_run"], event["details"]["result"],
                                  event["details"]["run_conclusion"]),
                                 ("4242", "missing", "success"))
                new = [r for kind, r in staged if kind == "contributions"][-1]
                self.assertEqual(new["budget"], dict(
                    record["budget"],
                    failed_tasks=record["budget"]["failed_tasks"] + 1,
                    attempts_used=record["budget"]["attempts_used"] + 1))
                # The failure that spends `failed_tasks` gets no fresh task:
                # the phase's human wait.
                limit = lc.budget_limit("failed_tasks", POLICY)
                spent = copy.deepcopy(record)
                spent["budget"]["failed_tasks"] = limit - 1
                _, staged, _ = recover(spent, results={graph(record): reading()})
                self.assertEqual(kinds(staged), ["exhaust_failed_tasks"])
                new = [r for kind, r in staged if kind == "contributions"][-1]
                self.assertEqual(engine.state_key(new), f"{spec[0]}.waiting_human")
                self.assertEqual((new["pending_human_action"]["counter"],
                                  new["budget"]["failed_tasks"]), ("failed_tasks", limit))

    def test_an_uncollected_artifact_is_waited_for(self):
        record = held(*STATES[1])
        ended = T - timedelta(minutes=tick_module.RESULT_COLLECTION_GRACE_MINUTES - 1)
        results = {graph(record): reading(publication=True, ended=ended)}
        _, staged, report = recover(record, results=results)
        self.assertEqual(staged, [])
        self.assertIn("to be collected", report[0]["decision"])
        _, staged, _ = recover(record, results=results, now=T + timedelta(minutes=1))
        self.assertEqual(kinds(staged), ["allocate_task_retry"])
        self.assertEqual([e for k, e in staged if k == "events"][0]["details"]["result"],
                         "uncollected")

    def test_an_artifact_that_will_never_be_collected_is_not_waited_for(self):
        record = held(*STATES[1])
        ended = T - timedelta(minutes=1)
        for never in ("rejected", "ambiguous", "outside the run inventory"):
            with self.subTest(never=never):
                results = {graph(record): dict(reading(publication=True, ended=ended),
                                               never_collected=never)}
                _, staged, _ = recover(record, results=results)
                self.assertEqual(kinds(staged), ["allocate_task_retry"])
                details = [e for k, e in staged if k == "events"][0]["details"]
                self.assertEqual((details["result"], details["never_collected"]),
                                 ("uncollected", never))

    def test_gone_and_collected_are_retried_at_once(self):
        record = held(*STATES[1])
        for results, collected, why in (
                ({graph(record): reading("gone", ended=None)}, frozenset(), "missing"),
                (None, frozenset({graph(record)}), "collected")):
            _, staged, _ = recover(record, results=results, collected=collected)
            self.assertEqual(kinds(staged), ["allocate_task_retry"], why)
            self.assertEqual([e for k, e in staged if k == "events"][0]["details"]["result"], why)

    def test_a_paused_record_is_unchanged(self):
        record = dict(held(*STATES[1]), paused=True)
        _, staged, _ = recover(record, results={graph(record): reading()})
        self.assertEqual(staged, [])

    def test_the_result_of_a_slow_publish_job_is_folded(self):
        """The regression of the gap: a tick between the completion of the
        graph and the upload of its publication charges nothing, and the
        Result that arrives later is folded by its success row."""
        record = held(*STATES[1])
        runs = [{"id": "4242", "name": graph(record), "status": "completed",
                 "conclusion": "success", "created_at": (T - timedelta(minutes=50)).isoformat()}]

        def tick(publications, results):
            snapshot = tick_module.Snapshot({"c": copy.deepcopy(record)}, {}, {})
            # The controller reads the branch at the head the Result names.
            with contextlib.redirect_stderr(io.StringIO()), mock.patch(
                    "pipeline.tick.collect.branch_head",
                    return_value={"head": publications[0]["head"]} if publications else None):
                return tick_module.tick(None, snapshot, policy=POLICY, now=T,
                                      publications=publications,
                                      observe=False, task_runs=runs, run_readings={
                                          k: {"result": v, "failure": None}
                                          for k, v in results.items()})

        out = tick([], {graph(record): reading("in_progress")})
        self.assertEqual(out.staged, [])
        out = tick([result(record, "published")], {graph(record): reading(publication=True)})
        found = [e["kind"] for kind, e in out.staged if kind == "events"]
        self.assertNotIn("allocate_task_retry", found)
        self.assertNotIn("record_late_effect", found)
        after = [r for kind, r in out.staged if kind == "contributions"][-1]
        self.assertEqual(engine.state_key(after), "development.waiting_ci")
        # The task was never reallocated: `task_total` is unchanged, and
        # `failed_tasks` holds the one count of the patch that was pushed.
        self.assertEqual(after["revision"], record["revision"])
        self.assertEqual(
            dict(after["budget"], reruns=None),
            dict(record["budget"], reruns=None,
                 failed_tasks=record["budget"]["failed_tasks"] + 1))


def listed(*records, run_ids=None):
    """The run listing of the tasks of ``records``, each run completed."""
    run_ids = run_ids or [str(4242 + i) for i in range(len(records))]
    return [{"id": run_id, "name": graph(r), "status": "completed", "conclusion": "success",
             "created_at": (T - timedelta(minutes=50)).isoformat()}
            for r, run_id in zip(records, run_ids)]


class TestTaskRunReadings(unittest.TestCase):

    def test_only_launched_tasks_with_a_completed_run_are_read_and_failures_are_isolated(self):
        one, two = held(*STATES[1]), held(*STATES[2])
        two["contribution_id"] = "example--other/3"
        two["active_task"]["dedupe_key"] = tasks.task_key("example--other/3", 1, 5,
                                                         tasks.SUBMISSION_REWRITE)
        idle = contribution(phase="handoff", activity="awaiting_submission", active_task=None)
        contributions = {"a": one, "b": two, "c": idle}
        runs = listed(one, two, run_ids=["11", "22"])
        calls = []

        def read(_api, run_id):
            calls.append(run_id)
            if run_id == "11":
                raise collect.CollectError("boom")
            return reading(run_id=run_id)

        with mock.patch("pipeline.tick.collect.worker_run_result", side_effect=read), \
                contextlib.redirect_stderr(io.StringIO()):
            got = tick_module.task_run_readings(None, contributions, runs)
        self.assertEqual(sorted(calls), ["11", "22"])
        self.assertEqual(list(got), [graph(two)])
        # A run that has not completed is not read.
        with mock.patch("pipeline.tick.collect.worker_run_result", side_effect=read):
            got = tick_module.task_run_readings(
                None, contributions, [dict(runs[0], status="in_progress"), runs[1]])
        self.assertEqual(list(got), [graph(two)])

    def test_the_collector_marks_what_it_cannot_collect(self):
        record = held(*STATES[1])
        runs = listed(record)
        listed_at = T
        before, after = (T - timedelta(minutes=5)).isoformat(), (T + timedelta(minutes=1)).isoformat()
        for uncollected, inventory, created, expected in (
                ({"4242": "rejected"}, frozenset({"4242"}), before, "rejected"),
                ({"4242": "ambiguous"}, frozenset({"4242"}), before, "ambiguous"),
                ({}, frozenset({"1"}), before, "outside the run inventory"),
                # A run created after the listing started is not out of reach.
                ({}, frozenset({"1"}), after, None),
                ({}, frozenset({"1"}), None, None),
                ({"4242": "download_failed"}, frozenset({"4242"}), before, None),
                ({}, frozenset({"4242"}), before, None),
                ({}, None, before, None)):
            with self.subTest(uncollected=uncollected, inventory=inventory, created=created):
                with mock.patch("pipeline.tick.collect.worker_run_result",
                                return_value=dict(reading(publication=True), created_at=created)):
                    got = tick_module.task_run_readings(
                        None, {"a": record}, runs, (uncollected, inventory, listed_at))
                self.assertEqual(got[graph(record)]["result"].get("never_collected"), expected)

    def test_a_run_whose_artifact_a_record_holds_is_a_collected_result(self):
        """The collector does not download an artifact a record lists in
        `processed_results`: the task it left requested is decided at
        once, as for a publication collected in the tick, and not after the
        wait for a download that never comes."""
        record = held(*STATES[1])
        ended = dict(reading(publication=True), created_at=(T - timedelta(minutes=5)).isoformat())
        with mock.patch("pipeline.tick.collect.worker_run_result", return_value=ended):
            got = tick_module.task_run_readings(
                None, {"a": record}, listed(record), ({}, frozenset({"1"}), T),
                frozenset({"4242"}))
        result = got[graph(record)]["result"]
        self.assertTrue(result["processed"])
        self.assertNotIn("never_collected", result)
        decided, _waiting, details = tick_module._result_missing(result, collected=False, now=T)
        self.assertEqual((decided, details["result"]), (True, "collected"))

    def test_the_processed_runs_are_read(self):
        with tempfile.TemporaryDirectory() as root:
            self.assertEqual(tick_module.processed_runs(root), frozenset())
            (Path(root) / ".processed").write_text("11 501\nbad\n12 x\n13 502\n")
            self.assertEqual(tick_module.processed_runs(root), frozenset({"11", "13"}))
        self.assertEqual(tick_module.processed_runs(None), frozenset())

    def test_the_collection_files_are_read(self):
        with tempfile.TemporaryDirectory() as root:
            self.assertEqual(tick_module.publication_collection(root), ({}, None, None))
            (Path(root) / ".uncollected").write_text(
                "11 rejected\n12 download_failed\n13 unknown\nx ambiguous\n14 ambiguous\n")
            (Path(root) / ".inventory").write_text("11\n\n12\n")
            (Path(root) / ".listed-at").write_text("2026-11-24T12:00:00Z\n")
            self.assertEqual(tick_module.publication_collection(root),
                             ({"11": "rejected", "12": "download_failed", "14": "ambiguous"},
                              frozenset({"11", "12"}),
                              datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)))
            (Path(root) / ".listed-at").write_text("not a time")
            self.assertIsNone(tick_module.publication_collection(root)[2])
        self.assertEqual(tick_module.publication_collection(None), ({}, None, None))


if __name__ == "__main__":
    unittest.main()
