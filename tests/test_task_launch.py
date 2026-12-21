# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The run id the workflow dispatch API answers a launch with is recorded
as `run_id` of the task file of the task."""

import contextlib
import io
import json
import unittest

from pipeline import schemas, task_build, tasks
from pipeline import tick as tick_module
from pipeline.steps import launch as task_launch
from tests.helpers import NOW, contribution, holding_task


def launched(**over) -> dict:
    rec, _ = holding_task(contribution(phase="development", activity="agent_running",
                                       revision=3))
    rec["active_task"]["launched_at"] = NOW
    rec["active_task"].update(over)
    return rec


def task_file(rec: dict, **over) -> dict:
    key = rec["active_task"]["dedupe_key"]
    return {"schema_version": 1, "evidence_id": task_build.evidence_id(key),
            "contribution_id": rec["contribution_id"], "kind": "task", "policy_version": "p",
            "collected_at": NOW, "summary": "s", "data": {"dedupe_key": key}, **over}


def line(rec: dict, run_id: str = "5001") -> dict:
    return {"contribution_id": rec["contribution_id"],
            "task_id": rec["active_task"]["dedupe_key"], "run_id": run_id}


class ListedRunIds(unittest.TestCase):
    """A run id the launch step did not publish is recorded by the next tick
    that lists the run."""

    def runs(self, rec: dict, *ids: str) -> list[dict]:
        return [{"id": i, "name": tasks.run_name(rec["active_task"]["dedupe_key"])}
                for i in ids]

    def test_a_task_file_without_a_run_id_takes_the_newest_listed_run(self):
        rec = launched()
        for file in (task_file(rec), task_file(rec, run_id=None)):
            staged = tick_module.listed_run_ids({file["evidence_id"]: file},
                                              self.runs(rec, "7002", "7001"))
            self.assertEqual(staged, [("evidence", dict(file, run_id="7002"))])
            self.assertEqual(schemas.errors("evidence", staged[0][1]), [])

    def test_a_recorded_run_id_and_an_unlisted_run_are_left_alone(self):
        rec = launched()
        file = task_file(rec, run_id="5001")
        self.assertEqual(tick_module.listed_run_ids({file["evidence_id"]: file},
                                                  self.runs(rec, "7002")), [])
        file = task_file(rec)
        for runs in (None, [], [{"id": "7002", "name": "another task"},
                                {"id": "7003", "name": None}]):
            self.assertEqual(tick_module.listed_run_ids({file["evidence_id"]: file}, runs), [])


class RecordRunIds(unittest.TestCase):
    def test_the_run_id_of_a_launched_task_is_recorded_on_its_task_file(self):
        rec = launched()
        task = task_file(rec)
        [new], report = task_launch.record({task["evidence_id"]: task}, [line(rec)])
        self.assertEqual(new, dict(task, run_id="5001"))
        self.assertEqual(report[0]["decision"], "recorded")
        schemas.validate("evidence", new)

    def test_another_task_or_a_recorded_run_is_left_alone(self):
        rec = launched()
        task = task_file(rec)
        other = dict(line(rec), task_id="another")
        self.assertEqual(task_launch.record({task["evidence_id"]: task}, [other])[0], [])
        stranger = dict(line(rec), contribution_id="other/proj/1")
        self.assertEqual(task_launch.record({task["evidence_id"]: task}, [stranger])[0], [])
        recorded = task_file(rec, run_id="4000")
        records, report = task_launch.record({task["evidence_id"]: recorded}, [line(rec)])
        self.assertEqual(records, [])
        self.assertIn("run 4000 is recorded", report[0]["decision"])

    def test_a_task_file_whose_run_is_unknown_takes_its_run_id(self):
        rec = launched()
        task = task_file(rec, run_id=None)
        schemas.validate("evidence", task)
        [new], _ = task_launch.record({task["evidence_id"]: task}, [line(rec)])
        self.assertEqual(new["run_id"], "5001")


class Dispatch(unittest.TestCase):
    def launch(self, rec: dict) -> dict:
        return tasks.launch(tasks.request_from_active(rec))

    def opener(self, answer: bytes, seen: list):
        def open_(req, timeout):
            seen.append(req)
            return contextlib.nullcontext(io.BytesIO(answer))
        return open_

    def test_the_dispatch_answers_the_run_id(self):
        rec, seen = launched(), []
        run_id = task_launch.dispatch("t", self.launch(rec),
                                      opener=self.opener(b'{"workflow_run_id": 5001}', seen))
        self.assertEqual(run_id, "5001")
        [req] = seen
        self.assertEqual(req.get_method(), "POST")
        self.assertTrue(req.full_url.endswith(
            "/repos/riseproject-dev/porting-agent/actions/workflows/worker.lock.yml/dispatches"))
        self.assertEqual(req.get_header("X-github-api-version"), "2026-03-10")
        body = json.loads(req.data)
        self.assertEqual(body["ref"], "main")
        self.assertEqual(set(body["inputs"]), set(task_launch.INPUTS))
        self.assertEqual(body["inputs"]["task_id"], rec["active_task"]["dedupe_key"])

    def test_a_dispatch_without_a_run_id_or_to_another_workflow_fails(self):
        rec = launched()
        with self.assertRaises(task_launch.LaunchError):
            task_launch.dispatch("t", self.launch(rec), opener=self.opener(b"", []))
        with self.assertRaises(task_launch.LaunchError):
            task_launch.dispatch("t", dict(self.launch(rec), workflow="controller.yml"),
                                 opener=self.opener(b'{"workflow_run_id": 1}', []))

    def test_a_failed_launch_does_not_stop_the_others(self):
        rec = launched()
        good = self.launch(rec)
        bad = dict(good, workflow="other.yml")
        launched_runs, failures = task_launch.launch_all(
            "t", [bad, good], opener=self.opener(b'{"workflow_run_id": 7}', []))
        self.assertEqual(launched_runs, [line(rec, "7")])
        self.assertEqual(len(failures), 1)


if __name__ == "__main__":
    unittest.main()
