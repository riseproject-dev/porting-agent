# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The planning gate reads the task from the task file the claim's queue
payload names.

Since the queue payload carries a reference to the task file instead of the
task, the gate that took the claim's payload as the task refused every plan
("task has no frozen tracking-issue description and URL"), and the planner
runs of ``example-org--widget/6`` (46398533646, 46401857570, 46404715610) failed
after their agent succeeded. These tests run the gate on the payload and the
task file as the controller builds them (``task_build``, ``tasks.queue_payload``)
for that live contribution."""

from __future__ import annotations

import contextlib
import copy
import hashlib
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


class Claim:
    """The claim of the live planning task as the dispatcher queues it, and
    the task file it names, committed at ``COMMIT``."""

    def __init__(self):
        self.record, self.evidence = live_record(), live_evidence()
        self.request = tasks.request_from_active(self.record)
        digest = task_build.file_digest_reader(None, self.evidence)
        self.task_record = task_build.build(self.record, self.evidence, policy=POLICY,
                                            now="2026-11-30T11:20:00+00:00", file_digest=digest)
        self.raw = task_build.file_bytes(self.task_record)
        self.files = {(task_file.CONTROL_REPO, COMMIT, task_build.path(self.task_record["evidence_id"])): self.raw}
        reference = task_file.reference(self.request["dedupe_key"], COMMIT,
                                        hashlib.sha256(self.raw).hexdigest())
        self.payload = tasks.queue_payload(self.request, control_repo_id="1234567890",
                                           reference=reference)
        self.assignment = {"version": 3, "dispatch_id": "d1", "claims": [{
            "claim_id": "c1", "work_id": "w1", "handle": "h1", "work": self.payload}]}

    def fetch(self, repository, ref, path):
        try:
            return self.files[(repository, ref, path)]
        except KeyError:
            raise task_file.Unavailable("no such file") from None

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
        identity = {"dispatch_id": "d1", "claim_id": "c1", "work_id": "w1", "claim_handle": "h1"}
        native = json.dumps(identity, sort_keys=True, separators=(",", ":"))
        stage = root / "claims" / hashlib.sha256(native.encode()).hexdigest() / "porting-out"
        stage.mkdir(parents=True)
        (stage / "plan.json").write_text(json.dumps(plan or self.plan()))
        (stage / "proposal.json").write_text(json.dumps(self.proposal()))
        (root / "work-queue.finish.jsonl").write_text(json.dumps(
            {"version": 3, "kind": "finish", "claim_handle": "h1",
             "parameters": {"outcome": "completed"}}))


class TestGate(unittest.TestCase):
    def setUp(self):
        self.claim = Claim()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def check(self, **kwargs):
        return plan_gate.check_stage(self.claim.assignment, self.root, self.root,
                                     fetch=self.claim.fetch, **kwargs)

    def test_the_payload_is_a_reference_and_holds_no_tracking_issue(self):
        """The regression: the payload the gate used as the task."""
        payload = self.claim.payload
        self.assertIn("task_file", payload)
        self.assertNotIn("context", payload)
        with self.assertRaisesRegex(plan_gate.PlanError, "no frozen tracking-issue"):
            plan_gate.validate(self.claim.plan(), self.claim.proposal(), payload)

    def test_a_plan_of_the_live_task_passes_with_a_reference_only_payload(self):
        self.claim.stage(self.root)
        self.assertIn("eligible", self.check())

    def test_the_task_resolved_by_its_own_step_is_checked_against_the_claim(self):
        self.claim.stage(self.root)
        task = plan_gate.resolve_task(self.claim.payload, self.claim.fetch)
        self.assertEqual(task["context"]["tracking_issue"]["url"], ISSUE)
        self.assertIn("eligible", self.check(task=task))
        for name, value in (("revision", 2), ("dedupe_key", "x@g0.r9:planning"),
                            ("contribution_id", "o/other"), ("task", "development")):
            other = copy.deepcopy(task)
            other[name] = value
            with self.assertRaisesRegex(plan_gate.PlanError, f"differs from the claim in {name}"):
                self.check(task=other)

    def test_a_plan_that_does_not_answer_the_frozen_issue_is_refused(self):
        plan = self.claim.plan()
        plan["tracking_issue_description_digest"] = "0" * 64
        self.claim.stage(self.root, plan)
        with self.assertRaisesRegex(plan_gate.PlanError, "description digest"):
            self.check()
        # ... and one that does not cite the issue the task file names.
        plan = self.claim.plan()
        plan["research"]["tracking_issue"]["sources"][0]["url"] = gate.REPORT_URL
        (self.root / "claims").rename(self.root / "old")
        self.claim.stage(self.root, plan)
        with self.assertRaisesRegex(plan_gate.PlanError, "original issue URL"):
            self.check()

    def test_a_file_the_claim_does_not_name_is_refused_or_unreadable(self):
        self.claim.stage(self.root)
        bad = copy.deepcopy(self.claim.assignment)
        bad["claims"][0]["work"]["task_file"]["sha256"] = "0" * 64
        with self.assertRaisesRegex(plan_gate.PlanError, "digest mismatch"):
            plan_gate.check_stage(bad, self.root, self.root, fetch=self.claim.fetch)
        self.claim.files.clear()
        with self.assertRaises(task_file.Unavailable):
            self.check()

    def test_a_task_carried_by_an_old_payload_needs_no_file(self):
        inline = gate.task() | {"instructions": "x"}
        self.assertEqual(plan_gate.resolve_task(inline), inline)

    def test_cancellation_needs_no_task(self):
        self.claim.stage(self.root)
        (self.root / "work-queue.finish.jsonl").write_text(json.dumps(
            {"version": 3, "kind": "finish", "claim_handle": "h1",
             "parameters": {"outcome": "cancelled"}}))
        self.claim.files.clear()
        self.assertIn("cancelled", self.check())


class TestCommandLine(unittest.TestCase):
    def run_gate(self, argv, claim, env=None):
        import os
        with mock.patch.dict(os.environ, {"ASSIGNMENT": json.dumps(claim.assignment)}), \
                mock.patch("task_file.gh_fetch", side_effect=claim.fetch), \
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
        claim = Claim()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            code, out, _ = self.run_gate(["--resolve-task", str(root / "gate/task.json")], claim)
            self.assertEqual((code, out.strip()), (0, f"resolved task {claim.task_record['evidence_id']}"))
            claim.stage(root / "staging")
            code, out, err = self.run_gate(
                ["--staging", str(root / "staging"), "--finish-root", str(root / "staging"),
                 "--resolved-task", str(root / "gate/task.json")], claim)
            self.assertEqual(code, 0, err)
            self.assertIn("eligible", out)

    def test_a_task_that_cannot_be_resolved_has_its_own_exit_status(self):
        claim = Claim()
        with tempfile.TemporaryDirectory() as tmp:
            claim.files.clear()
            code, _, _ = self.run_gate(["--resolve-task", str(Path(tmp) / "task.json")], claim)
            self.assertEqual(code, 3)
            claim = Claim()
            claim.assignment["claims"][0]["work"]["generation"] = 7
            code, _, err = self.run_gate(["--resolve-task", str(Path(tmp) / "task.json")], claim)
            self.assertEqual(code, 1)
            self.assertIn("differ in generation", err)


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
                job("safe_outputs", ("Resolve the task of the Claim for the completeness gate",
                                     "failure" if failed == "resolve" else "success"),
                    ("Require complete research before native queue Completion",
                     "failure" if failed == "gate" else "skipped" if failed == "resolve"
                     else "success"), conclusion="failure")]

    def test_a_task_that_cannot_be_resolved_is_a_failure_of_the_pipeline(self):
        found = pipeline_failure.classify(self.RUN, self.jobs("resolve"))
        self.assertEqual((found["job"], found["step"]), (
            "safe_outputs", "Resolve the task of the Claim for the completeness gate"))

    def test_a_plan_the_gate_refuses_is_the_tasks(self):
        self.assertIsNone(pipeline_failure.classify(self.RUN, self.jobs("gate")))

    def test_the_steps_are_those_of_the_workflow(self):
        text = (Path(__file__).parent.parent / ".github/workflows/planner.md").read_text()
        for step in pipeline_failure.SAFE_OUTPUTS_STEPS["planner.lock.yml"]:
            self.assertIn(f"- name: {step}\n", text)
        self.assertIn("--resolved-task", text)


if __name__ == "__main__":
    unittest.main()
