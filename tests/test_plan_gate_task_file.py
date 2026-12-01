# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The planning gate reads the task from the task file the dispatch inputs of
the run name.

A payload that carried a reference to the task file instead of the task was
once taken for the task, so the gate refused every plan ("task has no frozen
tracking-issue description and URL"), and the planner runs of
``example-org--widget/6`` (46398533646, 46401857570, 46404715610) failed after
their agent succeeded. These tests run the gate on the task file as the
controller builds it (``task_build``) for that live contribution."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import engine
import pipeline_failure
import plan_gate
import task_build
import task_file
import tasks
from tests import test_plan_gate as gate
from tests.helpers import policy

FIXTURE = Path(__file__).parent / "fixtures" / "live-widget-plan-gate"
POLICY = policy()
COMMIT = "d" * 40
CID = "example-org--widget/6"
ISSUE = "https://github.com/riseproject-dev/porting-agent/issues/6"


def live_record() -> dict:
    return engine.with_current_names(json.loads((FIXTURE / "record.json").read_text()))[0]


def live_evidence() -> dict:
    return {i["evidence_id"]: i for i in (json.loads(p.read_text())
                                         for p in (FIXTURE / "evidence").glob("*.json"))}


class Live:
    """The live planning task, the task file committed at ``COMMIT``, and
    the dispatch inputs of its run."""

    def __init__(self):
        self.record, self.evidence = live_record(), live_evidence()
        self.request = tasks.request_from_active(self.record)
        digest = task_build.file_digest_reader(None, self.evidence)
        self.task_record = task_build.build(self.record, self.evidence, policy=POLICY,
                                            now="2026-11-30T11:20:00+00:00", file_digest=digest)
        self.raw = task_build.file_bytes(self.task_record)
        self.files = {(task_file.CONTROL_REPO, COMMIT, task_build.path(self.task_record["evidence_id"])): self.raw}
        launch = tasks.launch(self.request)
        self.inputs = {"contribution_id": launch["contribution_id"], "task_id": launch["task_id"],
                       "revision": str(launch["revision"]), "task_file": launch["task_file"],
                       "ref": COMMIT}

    def environ(self) -> dict:
        return {"CONTRIBUTION_ID": self.inputs["contribution_id"],
                "TASK_ID": self.inputs["task_id"], "REVISION": self.inputs["revision"],
                "TASK_FILE": self.inputs["task_file"], "GITHUB_SHA": self.inputs["ref"]}

    def fetch(self, repository, ref, path):
        try:
            return self.files[(repository, ref, path)]
        except KeyError:
            raise task_file.Unavailable("no such file") from None

    def task(self):
        return plan_gate.resolve_task(self.inputs, self.fetch)

    def plan(self):
        d = gate.plan()
        issue = self.record["tracking_issue"]
        d["contribution_id"], d["expected_revision"] = CID, self.record["revision"]
        d["tracking_issue_description_digest"] = issue["description_digest"]
        d["research"]["tracking_issue"]["sources"][0]["url"] = issue["url"]
        return d

    def proposal(self):
        return gate.proposal() | {"contribution_id": CID,
                                  "expected_revision": self.record["revision"]}

    def stage(self, root: Path, plan=None):
        stage = root / "porting-out"
        stage.mkdir(parents=True)
        (stage / "plan.json").write_text(json.dumps(plan or self.plan()))
        (stage / "proposal.json").write_text(json.dumps(self.proposal()))


class TestGate(unittest.TestCase):
    def setUp(self):
        self.live = Live()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def check(self, task=None):
        return plan_gate.check_stage(self.root, task or self.live.task())

    def test_a_plan_of_the_live_task_passes(self):
        self.live.stage(self.root)
        self.assertIn("may be uploaded", self.check())

    def test_the_resolved_task_holds_the_frozen_issue(self):
        task = self.live.task()
        self.assertEqual(task["context"]["tracking_issue"]["url"], ISSUE)

    def test_a_plan_that_does_not_answer_the_frozen_issue_is_refused(self):
        plan = self.live.plan()
        plan["tracking_issue_description_digest"] = "0" * 64
        self.live.stage(self.root, plan)
        with self.assertRaisesRegex(plan_gate.PlanError, "description digest"):
            self.check()
        # ... and one that does not cite the issue the task file names.
        plan = self.live.plan()
        plan["research"]["tracking_issue"]["sources"][0]["url"] = gate.REPORT_URL
        (self.root / "porting-out").rename(self.root / "old")
        self.live.stage(self.root, plan)
        with self.assertRaisesRegex(plan_gate.PlanError, "original issue URL"):
            self.check()

    def test_inputs_of_another_task_are_refused_or_unreadable(self):
        with self.assertRaisesRegex(plan_gate.PlanError, "differ in revision"):
            plan_gate.resolve_task(dict(self.live.inputs, revision="9"), self.live.fetch)
        self.live.files.clear()
        with self.assertRaises(task_file.Unavailable):
            self.live.task()


class TestCommandLine(unittest.TestCase):
    def run_gate(self, argv, live, env=None):
        import os
        with mock.patch.dict(os.environ, live.environ()), \
                mock.patch("task_file.gh_fetch", side_effect=live.fetch), \
                mock.patch("sys.argv", ["plan_gate", *argv]), \
                contextlib.redirect_stdout(io.StringIO()) as out, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            try:
                exec(compile(Path(plan_gate.__file__).read_text(), plan_gate.__file__, "exec"),
                     {"__name__": "__main__", "__file__": plan_gate.__file__})
                code = 0
            except SystemExit as stop:
                code = stop.code
        return code, out.getvalue(), err.getvalue()

    def test_the_step_resolves_the_task_and_the_gate_reads_it(self):
        live = Live()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            code, out, _ = self.run_gate(["--resolve-task", str(root / "gate/task.json")], live)
            self.assertEqual((code, out.strip()), (0, f"resolved task {live.task_record['evidence_id']}"))
            live.stage(root / "staging")
            code, out, err = self.run_gate(
                ["--staging", str(root / "staging"),
                 "--resolved-task", str(root / "gate/task.json")], live)
            self.assertEqual(code, 0, err)
            self.assertIn("may be uploaded", out)

    def test_a_task_that_cannot_be_resolved_has_its_own_exit_status(self):
        live = Live()
        with tempfile.TemporaryDirectory() as tmp:
            live.files.clear()
            code, _, _ = self.run_gate(["--resolve-task", str(Path(tmp) / "task.json")], live)
            self.assertEqual(code, 3)
            live = Live()
            live.inputs["revision"] = "7"
            code, _, err = self.run_gate(["--resolve-task", str(Path(tmp) / "task.json")], live)
            self.assertEqual(code, 1)
            self.assertIn("differ in revision", err)


class TestPipelineFailure(unittest.TestCase):
    """A failure to resolve the task is the pipeline's, not the plan's."""

    RUN = {"status": "completed", "conclusion": "failure", "head_sha": "a" * 40,
           "updated_at": "2026-11-30T12:00:00Z", "path": ".github/workflows/planner.lock.yml"}

    @staticmethod
    def jobs(failed):
        def job(name, *steps, conclusion="success"):
            return {"name": name, "conclusion": conclusion, "steps": [
                {"name": n, "conclusion": c} for n, c in steps]}
        return [job("activation", ("Setup", "success")),
                job("agent", ("Execute Pi CLI", "success")),
                job("safe_outputs", ("Resolve the task of the run for the completeness gate",
                                     "failure" if failed == "resolve" else "success"),
                    ("Require complete research before the plan is uploaded",
                     "failure" if failed == "gate" else "skipped" if failed == "resolve"
                     else "success"), conclusion="failure")]

    def test_a_task_that_cannot_be_resolved_is_a_failure_of_the_pipeline(self):
        found = pipeline_failure.classify(self.RUN, self.jobs("resolve"))
        self.assertEqual((found["job"], found["step"]), (
            "safe_outputs", "Resolve the task of the run for the completeness gate"))

    def test_a_plan_the_gate_refuses_is_the_tasks(self):
        self.assertIsNone(pipeline_failure.classify(self.RUN, self.jobs("gate")))

    def test_the_steps_are_those_of_the_workflow(self):
        text = (Path(__file__).parent.parent / ".github/workflows/planner.md").read_text()
        for step in pipeline_failure.SAFE_OUTPUTS_STEPS["planner.lock.yml"]:
            self.assertIn(f"- name: {step}\n", text)
        self.assertIn("--resolved-task", text)


if __name__ == "__main__":
    unittest.main()
