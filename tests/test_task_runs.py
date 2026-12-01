# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The controller launches one planner or worker run per task and recovers a
task from its own run: the run is named by the task id, a run that never
starts or ends without a usable Result is retried within `task_recovery`, and
the runs in flight are capped by `concurrency.coding_workers`."""

from __future__ import annotations

import copy
import hashlib
import json
import unittest
from datetime import datetime, timedelta

import engine
import reconcile
import run_result
import schemas
import state
import task_file
import tasks
from tests.helpers import NOW, committed_history, contribution, holding_task, policy

POLICY = policy()
T0 = datetime.fromisoformat(NOW)


def running(launched_at: str | None = NOW, **over) -> dict:
    """A record in `development.agent_running` holding a repair task."""
    rec, _ = holding_task(contribution(phase="development", activity="agent_running",
                                       revision=3, **over))
    rec["active_task"]["launched_at"] = launched_at
    schemas.validate("contribution", rec)
    return rec


def run(key: str, *, status: str = "completed", conclusion: str | None = "success",
        run_id: str = "5001", created: datetime = T0 + timedelta(minutes=1)) -> dict:
    return {"id": run_id, "workflow": "worker.lock.yml", "name": tasks.run_name(key),
            "status": status, "conclusion": conclusion if status == "completed" else None,
            "created_at": created.isoformat(), "updated_at": created.isoformat(),
            "event": "workflow_dispatch", "head_branch": "main"}


def missing(run_id: str = "5001") -> dict:
    """A reading of a completed run that uploaded no publication."""
    return {"result": {"run_id": run_id, "status": "completed", "conclusion": "success",
                       "ended_at": NOW, "publication": False},
            "failure": None}


class TaskRunRecovery(unittest.TestCase):
    def recover(self, rec: dict, *, runs, readings=None, now=T0 + timedelta(hours=1),
                collected=frozenset(), pipeline=None, manual=False):
        contributions = {"c": rec}
        staged, report = reconcile.task_run_recovery(
            contributions, runs=runs, readings=readings, now=now, policy=POLICY,
            evidence=committed_history(rec), collected=collected, pipeline=pipeline,
            manual=manual)
        return contributions["c"], staged, report

    def test_unlaunched_task_waits_for_its_launch(self):
        rec = running(launched_at=None)
        new, staged, report = self.recover(rec, runs=[])
        self.assertIs(new, rec)
        self.assertEqual(staged, [])
        self.assertEqual(report[0]["decision"], "waiting for its launch")

    def test_unlaunched_task_whose_id_names_a_run_is_retried(self):
        # The id is spent: `task_launches` never launches it, so recovery
        # replaces the task instead of waiting for a launch that never comes.
        rec = running(launched_at=None)
        key = rec["active_task"]["dedupe_key"]
        for status in ("completed", "in_progress"):
            with self.subTest(status=status):
                new, staged, report = self.recover(
                    copy.deepcopy(rec), runs=[run(key, status=status)])
                self.assertEqual(new["revision"], rec["revision"] + 1)
                self.assertNotEqual(new["active_task"]["dedupe_key"], key)
                self.assertIsNone(new["active_task"]["launched_at"])
                event = [r for kind, r in staged if kind == "events"][0]
                self.assertEqual(event["kind"], "allocate_task_retry")
                self.assertEqual(event["details"]["run_state"], "spent")
                self.assertEqual(event["details"]["worker_run"], "5001")
                self.assertEqual(report[0]["run"], "5001")

    def test_unlaunched_task_waits_without_the_listing(self):
        rec = running(launched_at=None)
        new, staged, report = self.recover(rec, runs=None)
        self.assertIs(new, rec)
        self.assertEqual(staged, [])

    def test_no_listing_decides_nothing(self):
        rec = running()
        new, staged, report = self.recover(rec, runs=None)
        self.assertEqual(staged, [])
        self.assertIn("could not be listed", report[0]["decision"])

    def test_run_not_listed_is_waited_for_after_the_launch(self):
        rec = running()
        _, staged, report = self.recover(rec, runs=[], now=T0 + timedelta(minutes=10))
        self.assertEqual(staged, [])
        self.assertIn("to be listed", report[0]["decision"])

    def test_run_that_never_started_is_retried_within_task_recovery(self):
        rec = running()
        new, staged, report = self.recover(rec, runs=[], now=T0 + timedelta(minutes=31))
        self.assertEqual(new["revision"], rec["revision"] + 1)
        self.assertEqual(new["active_task"]["attempt"], 2)
        self.assertIsNone(new["active_task"]["launched_at"])
        self.assertNotEqual(new["active_task"]["dedupe_key"], rec["active_task"]["dedupe_key"])
        event = [r for kind, r in staged if kind == "events"][0]
        self.assertEqual(event["kind"], "allocate_task_retry")
        self.assertEqual(event["details"]["result"], "unstarted")
        self.assertIn("new revision", report[0]["decision"])

    def test_run_in_flight_is_waited_for(self):
        rec = running()
        key = rec["active_task"]["dedupe_key"]
        _, staged, report = self.recover(rec, runs=[run(key, status="in_progress")])
        self.assertEqual(staged, [])
        self.assertEqual(report[0]["run"], "5001")
        self.assertIn("waiting for run 5001", report[0]["decision"])

    def test_completed_run_without_publication_is_retried(self):
        rec = running()
        key = rec["active_task"]["dedupe_key"]
        new, staged, _ = self.recover(rec, runs=[run(key)], readings={key: missing()})
        event = [r for kind, r in staged if kind == "events"][0]
        self.assertEqual(event["kind"], "allocate_task_retry")
        self.assertEqual(event["details"]["worker_run"], "5001")
        self.assertEqual(event["details"]["run_state"], "completed")
        self.assertEqual(new["revision"], rec["revision"] + 1)

    def test_completed_run_not_read_waits(self):
        rec = running()
        key = rec["active_task"]["dedupe_key"]
        _, staged, report = self.recover(rec, runs=[run(key)], readings={})
        self.assertEqual(staged, [])
        self.assertIn("was not read", report[0]["decision"])

    def test_artifact_not_collected_yet_is_waited_for(self):
        rec = running()
        key = rec["active_task"]["dedupe_key"]
        reading = {"result": {"run_id": "5001", "status": "completed", "conclusion": "success",
                              "ended_at": (T0 + timedelta(minutes=50)).isoformat(),
                              "publication": True}, "failure": None}
        _, staged, report = self.recover(rec, runs=[run(key)], readings={key: reading})
        self.assertEqual(staged, [])
        self.assertIn("to be collected", report[0]["decision"])

    def test_run_named_by_another_task_is_not_the_run_of_the_task(self):
        rec = running()
        _, staged, report = self.recover(rec, runs=[run("example--proj/12@g0.r2:x")],
                                         now=T0 + timedelta(minutes=10))
        self.assertEqual(staged, [])
        self.assertIn("to be listed", report[0]["decision"])

    def pipeline_failure(self, version: str) -> dict:
        reading = missing()
        reading["failure"] = {"run_id": "5001", "pipeline": True, "job": "agent",
                              "step": "Start MCP Gateway", "version": version,
                              "ended_at": NOW, "count": 1}
        return reading

    def test_pipeline_failure_is_held_at_the_same_version(self):
        rec = running()
        key = rec["active_task"]["dedupe_key"]
        _, staged, report = self.recover(rec, runs=[run(key, conclusion="failure")],
                                         readings={key: self.pipeline_failure("v1")},
                                         pipeline="v1", now=T0 + timedelta(minutes=10))
        self.assertEqual(staged, [])
        self.assertTrue(report[0]["decision"].startswith("held:"))
        self.assertIn("alert", report[0])

    def test_pipeline_failure_is_released_free_once_the_code_changed(self):
        rec = running()
        key = rec["active_task"]["dedupe_key"]
        new, staged, _ = self.recover(rec, runs=[run(key, conclusion="failure")],
                                      readings={key: self.pipeline_failure("v1")},
                                      pipeline="v2")
        event = [r for kind, r in staged if kind == "events"][0]
        self.assertEqual(event["kind"], "reallocate_after_pipeline_failure")
        self.assertEqual(new["active_task"]["attempt"], rec["active_task"]["attempt"])
        self.assertEqual(new["budget"]["attempts_used"], rec["budget"]["attempts_used"])

    def test_task_run_of_takes_the_newest_run_of_the_task(self):
        key = "example--proj/12@g0.r3:development_repair"
        older = run(key, run_id="1", created=T0)
        newer = run(key, run_id="2", created=T0 + timedelta(minutes=5))
        self.assertEqual(reconcile.task_run_of(key, [older, newer])["id"], "2")
        self.assertIsNone(reconcile.task_run_of(key, [run("other", run_id="3")]))


class TaskLaunches(unittest.TestCase):
    def launch(self, records: list[dict], runs, *, workers: int = 2):
        contributions = {str(i): r for i, r in enumerate(records)}
        evidence = {}
        for r in records:
            evidence.update(committed_history(r))
        out = reconcile.TickOutput(report={"controller": {"alerts": []}})
        pol = copy.deepcopy(POLICY)
        pol["concurrency"]["coding_workers"] = workers
        launches = reconcile.task_launches(contributions, out, evidence, runs=runs,
                                           policy=pol, now=NOW, skip=frozenset())
        return launches, out

    def other(self, number: int, requested: str) -> dict:
        rec = running(launched_at=None)
        cid = f"example--proj/{number}"
        rec["contribution_id"] = cid
        rec["active_task"] = dict(rec["active_task"], requested_at=requested,
                                  dedupe_key=tasks.task_key(cid, 0, 3, "development_repair"))
        return rec

    def test_a_committed_task_is_launched_and_recorded(self):
        rec = running(launched_at=None)
        launches, out = self.launch([rec], runs=[])
        self.assertEqual(launches, [tasks.launch(tasks.request_from_active(rec))])
        self.assertEqual(launches[0]["workflow"], "worker.lock.yml")
        self.assertEqual(launches[0]["task_file"],
                         task_file.evidence_id(rec["active_task"]["dedupe_key"]))
        staged = [r for kind, r in out.staged if kind == "contributions"]
        self.assertEqual(staged[0]["active_task"]["launched_at"], NOW)
        schemas.validate("contribution", staged[0])

    def test_nothing_is_launched_without_the_run_listing(self):
        launches, out = self.launch([running(launched_at=None)], runs=None)
        self.assertEqual(launches, [])
        self.assertEqual(out.staged, [])
        self.assertTrue(out.report["controller"]["alerts"])

    def test_a_task_without_its_task_file_waits(self):
        rec = running(launched_at=None)
        contributions = {"c": rec}
        out = reconcile.TickOutput(report={"controller": {"alerts": []}})
        launches = reconcile.task_launches(contributions, out, {}, runs=[], policy=POLICY,
                                           now=NOW, skip=frozenset())
        self.assertEqual(launches, [])

    def test_runs_in_flight_count_against_the_cap(self):
        first = self.other(1, "2026-11-18T10:00:00+00:00")
        second = self.other(2, "2026-11-18T11:00:00+00:00")
        busy = run("example--proj/9@g0.r1:planning", status="in_progress")
        launches, out = self.launch([second, first], runs=[busy], workers=2)
        self.assertEqual([item["contribution_id"] for item in launches], ["example--proj/1"])
        self.assertEqual(out.report["task_launch_deferred"][0]["contribution"], "example--proj/2")

    def test_a_launched_task_not_listed_yet_counts_as_in_flight(self):
        launched = self.other(1, "2026-11-18T10:00:00+00:00")
        launched["active_task"]["launched_at"] = NOW
        waiting = self.other(2, "2026-11-18T11:00:00+00:00")
        launches, _ = self.launch([launched, waiting], runs=[], workers=1)
        self.assertEqual(launches, [])

    def test_a_task_that_has_a_run_is_never_launched_again(self):
        rec = running(launched_at=None)
        launches, _ = self.launch([rec], runs=[run(rec["active_task"]["dedupe_key"])])
        self.assertEqual(launches, [])

    def test_planning_runs_in_the_planner(self):
        self.assertEqual(tasks.workflow_for("planning"), "planner.lock.yml")
        self.assertEqual(tasks.workflow_for("submission_rewrite"), "worker.lock.yml")


class RecordMigration(unittest.TestCase):
    def test_queue_fields_are_retired(self):
        rec = running()
        old = copy.deepcopy(rec)
        old.update(queue_work_id=None, queue_claim_handle="h", queue_result_id=None,
                   proposal_artifact={"work_id": "w", "claim_id": "c", "artifact_id": 1,
                                      "name": "claim-x-porting-out", "digest": "sha256:" + "0" * 64,
                                      "run_id": "1", "result_commit": "q", "outcome": "published"})
        task = dict(old["active_task"], dispatched_run_id="9", dispatch_counted_from=NOW)
        del task["launched_at"]
        old["active_task"] = task
        self.assertTrue(state.needs_field_migration(old))
        new, event = state.migrate_record_fields(old, now=NOW)
        self.assertNotIn("queue_claim_handle", new)
        self.assertEqual(set(new["proposal_artifact"]),
                         {"artifact_id", "name", "digest", "run_id", "outcome"})
        self.assertNotIn("dispatched_run_id", new["active_task"])
        # A task from before counts as launched when it was requested.
        self.assertEqual(new["active_task"]["launched_at"], new["active_task"]["requested_at"])
        self.assertIn("active_task.dispatched_run_id", event["details"]["removed"])
        self.assertFalse(state.needs_field_migration(new))

    def test_a_lost_dispatch_wait_becomes_a_task_failure(self):
        rec = contribution(phase="development", activity="waiting_human")
        rec["pending_human_action"] = {"kind": "dispatch_failed", "requested_at": NOW,
                                       "reminded_at": None, "escalated_at": None,
                                       "counter": "dispatch_recovery",
                                       "pipeline_version": "v", "credit": ["task_total"]}
        new, _added, _removed = engine.with_defaults(rec)
        self.assertEqual(new["pending_human_action"]["kind"], "task_failed")
        self.assertEqual(new["pending_human_action"]["counter"], "task_recovery")
        self.assertNotIn("credit", new["pending_human_action"])
        schemas.validate("contribution", new)


TASK = {"task": "development_repair", "contribution_id": "example--proj/12", "revision": 3,
        "generation": 0, "dedupe_key": "example--proj/12@g0.r3:development_repair",
        "context": {}}
REF = "1" * 40


def task_document(data: dict) -> bytes:
    eid = task_file.evidence_id(data["dedupe_key"])
    return json.dumps({"kind": "task", "evidence_id": eid, "data": data}).encode()


def inputs(**over) -> dict:
    found = {"contribution_id": "example--proj/12", "task_id": TASK["dedupe_key"],
             "revision": "3", "task_file": task_file.evidence_id(TASK["dedupe_key"]),
             "ref": REF}
    found.update(over)
    return found


class TaskFileResolve(unittest.TestCase):
    def test_the_task_of_the_inputs_is_resolved_at_the_run_commit(self):
        raw = task_document(TASK)
        seen = []

        def fetch(repository, ref, path):
            seen.append((repository, ref, path))
            return raw
        resolved = task_file.resolve(inputs(), fetch)
        self.assertEqual(seen, [(task_file.CONTROL_REPO, REF,
                                 task_file.path_of(inputs()["task_file"]))])
        self.assertEqual(resolved["task_file"]["sha256"], hashlib.sha256(raw).hexdigest())
        self.assertEqual(resolved["task_file"]["ref"], REF)

    def test_inputs_that_name_another_task_are_refused(self):
        raw = task_document(TASK)
        for bad in (inputs(revision="4"), inputs(contribution_id="other--proj/1"),
                    inputs(task_file="task-" + "0" * 32), inputs(ref="main"),
                    inputs(revision="x")):
            with self.subTest(bad=bad), self.assertRaises(task_file.Refused):
                task_file.resolve(bad, lambda *_: raw)

    def test_a_file_of_another_task_is_refused(self):
        other = dict(TASK, revision=4)
        raw = json.dumps({"kind": "task", "evidence_id": inputs()["task_file"],
                          "data": other}).encode()
        with self.assertRaises(task_file.Refused):
            task_file.resolve(inputs(), lambda *_: raw)


class RunResult(unittest.TestCase):
    def artifact(self, **over) -> dict:
        found = {"id": 77, "name": "porting-out", "expired": False,
                 "digest": "sha256:" + "a" * 64, "workflow_run": {"id": 5001}}
        found.update(over)
        return found

    def test_the_one_proposal_artifact_of_the_run(self):
        art = run_result.select([self.artifact(), {"name": "agent", "id": 1}],
                                run_id="5001", run_attempt=1)
        self.assertEqual((art.artifact_id, art.name, art.run_id), (77, "porting-out", "5001"))

    def test_no_usable_artifact_is_refused(self):
        for artifacts, attempt in (([], 1), ([self.artifact(), self.artifact(id=78)], 1),
                                   ([self.artifact(workflow_run={"id": 9})], 1),
                                   ([self.artifact(expired=True)], 1),
                                   ([self.artifact(digest="")], 1),
                                   ([self.artifact()], 2)):
            with self.subTest(artifacts=artifacts, attempt=attempt), \
                    self.assertRaises(run_result.ResultError):
                run_result.select(artifacts, run_id="5001", run_attempt=attempt)

    def test_the_bytes_must_match_the_digest(self):
        data = b"zip"
        art = run_result.ProposalArtifact(1, "porting-out",
                                          "sha256:" + hashlib.sha256(data).hexdigest(), "1", 1)
        run_result.check_bytes(data, art)
        with self.assertRaises(run_result.ResultError):
            run_result.check_bytes(b"other", art)


if __name__ == "__main__":
    unittest.main()
