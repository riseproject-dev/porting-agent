# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""A Claim the MCP gateway kept the agent from finishing is the pipeline's."""

import json
import os
import tempfile
import unittest
from pathlib import Path

import yaml

import claim_finish
import pipeline_failure

ROOT = Path(__file__).parents[1]

# The lines the gateway wrote in planner run 46478941019 (`work-queue.log`),
# and the matching event of `rpc-messages.jsonl`.
DENIED = ('[2026-11-30T18:11:59.711Z] [WARN] [difc] [DIFC-DENIED] {"server_id":"work-queue",'
          '"tool_name":"work_queue_claim_finish","description":"noop resource (no restrictions)",'
          '"reason":"Resource \'noop resource (no restrictions)\' has lower integrity than agent '
          'requires. The agent cannot read data with integrity below \\"approved\\""}\n')
RPC = json.dumps({"timestamp": "2026-11-30T18:11:59.711Z", "event": "difc_filtered",
                  "_schema": "rpc-message/v2", "server_id": "work-queue",
                  "tool_name": "work_queue_claim_finish", "reason": "integrity"}) + "\n"
FILTERED_READ = json.dumps({"event": "difc_filtered", "server_id": "github",
                            "tool_name": "issue_read", "reason": "integrity"}) + "\n"
FINISH = json.dumps({"version": 3, "intent_id": "i", "kind": "finish", "claim_handle": "h1",
                     "parameters": {"outcome": "completed"}}) + "\n"


def artifact(tmp: str, *, finish: str | None = None, logs: dict[str, str] | None = None) -> Path:
    root = Path(tmp) / "agent"
    (root / "mcp-logs").mkdir(parents=True)
    if finish is not None:
        (root / claim_finish.FINISH).write_text(finish)
    for name, text in (logs or {}).items():
        (root / "mcp-logs" / name).write_text(text)
    return root


class TestClaimFinish(unittest.TestCase):
    def test_a_finish_denied_by_the_gateway_fails_the_check(self):
        for logs in ({"work-queue.log": "[INFO] started\n" + DENIED},
                     {"rpc-messages.jsonl": RPC}):
            with self.subTest(logs=list(logs)), tempfile.TemporaryDirectory() as tmp:
                ok, why = claim_finish.check(artifact(tmp, logs=logs))
                self.assertFalse(ok)
                self.assertIn("work-queue/work_queue_claim_finish", why)
                self.assertIn("failure of the pipeline", why)

    def test_a_staged_finish_passes_whatever_was_denied(self):
        with tempfile.TemporaryDirectory() as tmp:
            ok, _ = claim_finish.check(artifact(tmp, finish=FINISH,
                                                logs={"work-queue.log": DENIED}))
            self.assertTrue(ok)

    def test_a_missing_finish_without_a_denial_is_left_to_the_gates(self):
        with tempfile.TemporaryDirectory() as tmp:
            ok, why = claim_finish.check(artifact(tmp, logs={"rpc-messages.jsonl": FILTERED_READ,
                                                             "github.log": DENIED.replace(
                                                                 "work-queue", "github")}))
            self.assertTrue(ok)
            self.assertIn("the gates that follow decide", why)
        with tempfile.TemporaryDirectory() as tmp:
            self.assertTrue(claim_finish.check(Path(tmp) / "absent")[0])

    def test_an_empty_or_other_intent_file_is_no_finish(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = artifact(tmp, finish='{"kind": "submit"}\nnot json\n',
                            logs={"work-queue.log": DENIED})
            self.assertFalse(claim_finish.finished(root))
            self.assertFalse(claim_finish.check(root)[0])

    def test_links_are_not_followed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = artifact(tmp)
            outside = Path(tmp) / "outside.log"
            outside.write_text(DENIED)
            os.symlink(outside, root / "mcp-logs" / "work-queue.log")
            self.assertEqual(claim_finish.denials(root), [])
            finish = Path(tmp) / "finish"
            finish.write_text(FINISH)
            os.symlink(finish, root / claim_finish.FINISH)
            self.assertFalse(claim_finish.finished(root))

    def test_the_command_exits_one_only_for_a_denied_finish(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = artifact(tmp, logs={"work-queue.log": DENIED})
            self.assertEqual(claim_finish.main(["--agent-root", str(root)]), 1)
            (root / claim_finish.FINISH).write_text(FINISH)
            self.assertEqual(claim_finish.main(["--agent-root", str(root)]), 0)


class TestClassification(unittest.TestCase):
    @staticmethod
    def run_of(workflow: str) -> dict:
        return {"status": "completed", "conclusion": "failure", "head_sha": "a" * 40,
                "updated_at": "2026-11-30T18:12:40Z", "path": f".github/workflows/{workflow}"}

    @staticmethod
    def jobs(failed: str, later: str) -> list[dict]:
        return [{"name": "activation", "conclusion": "success", "steps": []},
                {"name": "agent", "conclusion": "success",
                 "steps": [{"name": "Execute Pi CLI", "conclusion": "success"}]},
                {"name": "safe_outputs", "conclusion": "failure", "steps": [
                    {"name": failed, "conclusion": "failure"},
                    {"name": later, "conclusion": "skipped"}]}]

    def test_a_denied_finish_is_a_failure_of_the_pipeline_in_both_agents(self):
        gate = "Require complete research before native queue Completion"
        for workflow in ("planner.lock.yml", "worker.lock.yml"):
            with self.subTest(workflow=workflow):
                found = pipeline_failure.classify(self.run_of(workflow),
                                                  self.jobs(claim_finish.STEP, gate))
                self.assertEqual((found["pipeline"], found["job"], found["step"]),
                                 (True, "safe_outputs", claim_finish.STEP))

    def test_the_gate_refusing_a_missing_finish_stays_the_tasks(self):
        gate = "Require complete research before native queue Completion"
        jobs = self.jobs(gate, "Upload")
        jobs[2]["steps"].insert(0, {"name": claim_finish.STEP, "conclusion": "success"})
        self.assertIsNone(pipeline_failure.classify(self.run_of("planner.lock.yml"), jobs))

    def test_the_step_runs_before_the_gates_in_both_locks(self):
        for name, before in (("planner", "Require complete research before native queue Completion"),
                             ("worker", None)):
            with self.subTest(workflow=name):
                lock = yaml.safe_load((ROOT / f".github/workflows/{name}.lock.yml").read_text())
                steps = [s.get("name") for s in lock["jobs"]["safe_outputs"]["steps"]]
                self.assertIn(claim_finish.STEP, steps)
                self.assertIn(claim_finish.STEP,
                              pipeline_failure.SAFE_OUTPUTS_STEPS[f"{name}.lock.yml"])
                if before:
                    self.assertLess(steps.index(claim_finish.STEP), steps.index(before))
                step = next(s for s in lock["jobs"]["safe_outputs"]["steps"]
                            if s.get("name") == claim_finish.STEP)
                self.assertIn("python -m claim_finish --agent-root", step["run"])
                self.assertNotIn("continue-on-error", step)


if __name__ == "__main__":
    unittest.main()
