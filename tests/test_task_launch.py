# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The run id the workflow dispatch API answers a launch with is recorded
beside the rows as `active_task.run_id`."""

import contextlib
import io
import json
import unittest

import schemas
import task_launch
import tasks
from tests.helpers import NOW, contribution, holding_task


def launched(**over) -> dict:
    rec, _ = holding_task(contribution(phase="development", activity="agent_running",
                                       revision=3))
    rec["active_task"]["launched_at"] = NOW
    rec["active_task"].update(over)
    return rec


def line(rec: dict, run_id: str = "5001") -> dict:
    return {"contribution_id": rec["contribution_id"],
            "task_id": rec["active_task"]["dedupe_key"], "run_id": run_id}


class RecordRunIds(unittest.TestCase):
    def test_the_run_id_of_a_launched_task_is_recorded(self):
        rec = launched()
        [new], report = task_launch.record({"p": rec}, [line(rec)], now=NOW)
        self.assertEqual(new["active_task"]["run_id"], "5001")
        self.assertEqual(dict(new, active_task=rec["active_task"]), rec)
        self.assertEqual(report[0]["decision"], "recorded")
        schemas.validate("contribution", new)

    def test_another_task_or_a_recorded_run_is_left_alone(self):
        rec = launched()
        other = dict(line(rec), task_id="another")
        self.assertEqual(task_launch.record({"p": rec}, [other], now=NOW)[0], [])
        unlaunched = launched(launched_at=None)
        self.assertEqual(task_launch.record({"p": unlaunched}, [line(unlaunched)], now=NOW)[0],
                         [])
        recorded = launched(run_id="4000")
        records, report = task_launch.record({"p": recorded}, [line(recorded)], now=NOW)
        self.assertEqual(records, [])
        self.assertIn("run 4000 is recorded", report[0]["decision"])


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
