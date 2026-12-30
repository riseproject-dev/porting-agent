# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Planner, direct task launches, and automatic pickup contracts."""

import json
import unittest
from datetime import datetime
from pathlib import Path

import yaml

from pipeline import inventory, tasks
from pipeline.common import load_policy
from pipeline.steps import decide as controller
from tests.helpers import task_node

ROOT = Path(__file__).parents[1]
WORKFLOWS = ROOT / ".github/workflows"


def source(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / f"{name}.md").read_text().split("---", 2)[1])


def workflow(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text())


def manifest(name: str) -> dict:
    prefix = "# gh-aw-manifest: "
    line = next(
        line for line in (WORKFLOWS / f"{name}.lock.yml").read_text().splitlines()
        if line.startswith(prefix)
    )
    return json.loads(line.removeprefix(prefix))


class TestAgentWorkflowContracts(unittest.TestCase):
    def test_authored_sources_have_one_generated_lock_each(self):
        for name in ("worker", "planner"):
            self.assertTrue((WORKFLOWS / f"{name}.md").is_file())
            self.assertTrue((WORKFLOWS / f"{name}.lock.yml").is_file())
            compiled = manifest(name)
            setup = [
                action
                for action in compiled["actions"]
                if action["repo"] == "github/gh-aw-actions/setup"
            ]
            self.assertEqual(len(setup), 1)

    def test_no_cap_on_the_runs_in_flight(self):
        """The controller launches every committed task: only the runners
        bound how many planner and worker runs execute at once."""
        self.assertNotIn("concurrency", load_policy())
        self.assertFalse((WORKFLOWS / "dispatcher.md").exists())
        self.assertFalse((WORKFLOWS / "dispatcher.lock.yml").exists())

    def test_planner_and_worker_runs_do_not_wait_for_each_other(self):
        """Each run has its own concurrency group, so any number of planner
        and worker runs execute at once, bounded by the controller's cap and
        the runners."""
        for name in ("planner", "worker"):
            with self.subTest(name):
                source_group = source(name)["concurrency"]
                self.assertEqual(source_group["group"],
                                 "gh-aw-${{ github.workflow }}-${{ github.run_id }}")
                group = workflow(f"{name}.lock.yml")["concurrency"]
                self.assertIn("github.run_id", group["group"])
                self.assertNotIn("queue", group)

    def test_current_queued_canary_is_selected_without_manual_intervention(self):
        contribution = json.loads(
            (ROOT / "tests/fixtures/canary-queued-state.json").read_text()
        )
        issue = {
            "id": contribution["tracking_issue"]["id"],
            "number": 1,
            "title": "[upstreaming] ciso8601 riscv64 wheel support",
            "body": contribution["tracking_issue"]["description"],
            "labels": [{"name": "upstreaming-request"}],
        }
        def tick(record, provisions=None):
            return controller.tick(
                contributions={"c": record},
                consumed={},
                policy=load_policy(),
                inputs=controller.Inputs(
                    now=datetime.fromisoformat("2026-11-22T02:30:00+00:00"),
                    tracking_issues={1: issue},
                    provisions=provisions or {},
                ),
            )

        # Provisioning begins in a tick of its own; no task is requested
        # before the fork exists.
        begun = tick(contribution)
        self.assertEqual(begun.requested_effects, [])
        contribution = [r for k, r in begun.staged if k == "contributions"][-1]
        self.assertEqual((contribution["phase"], contribution["activity"]),
                         ("queued", "provisioning"))
        waiting = tick(contribution)
        self.assertEqual((waiting.requested_effects, waiting.report["selected"]), ([], []))
        # The pass of the next run creates the fork; its outcome, with the
        # controller's own read of the fork and the branch, is folded, and
        # the planning task is selected in that tick.
        up = contribution["upstream"]
        fork = "riseproject-upstreaming/ciso8601"
        result = tick(contribution, {contribution["contribution_id"]: {
            "contribution_id": contribution["contribution_id"],
            "revision": contribution["revision"], "base_sha": up["base_sha"],
            "status": "provisioned", "failure": None, "run_id": "1",
            "read": {"repository_id": 99, "name": fork, "parent_id": up["repository_id"],
                     "head_sha": up["base_sha"]}}})
        self.assertEqual([r["kind"] for k, r in result.staged if k == "events"][0],
                         "provision_fork")
        self.assertEqual(
            result.report["selected"],
            [{"contribution": "closeio--ciso8601/1", "task": "planning"}],
        )
        self.assertEqual(len(result.requested_effects), 1)
        staged = [record for kind, record in result.staged if kind == "contributions"][-1]
        request = tasks.request_from_active(staged)
        node = task_node(
            request,
            staged,
            allowed_paths=[".github/workflows/*"],
        )
        self.assertEqual(node["workflow"], "planner.lock.yml")
        self.assertEqual(
            node["payload"]["context"]["tracking_issue"]["description_digest"],
            "9f58bffa65d7e7df0206ae1130ce6eb5e218181b966839f2e609c05e8baa7ebb",
        )
        self.assertLess(
            len(json.dumps(node["payload"], separators=(",", ":")).encode()), 15_500
        )


class TestPlannerSecurityAndContinuation(unittest.TestCase):
    def test_planner_is_authenticated_read_only_and_complete(self):
        planner = source("planner")
        self.assertEqual(
            planner["permissions"],
            {
                "contents": "read",
                "issues": "read",
                "pull-requests": "read",
                "actions": "read",
                "id-token": "write",
            },
        )
        github = planner["mcp-servers"]["github-authenticated"]
        self.assertEqual(github["env"]["GITHUB_READ_ONLY"], "1")
        self.assertEqual(
            github["env"]["GITHUB_PERSONAL_ACCESS_TOKEN"], "${{ github.token }}"
        )
        text = (WORKFLOWS / "planner.md").read_text()
        for required in (
            "Read the ENTIRE issue description",
            "full upstream issue and PR corpus",
            "actual PR reviews and review threads",
            "project_graph_query",
            "public PyPI",
            "https://pypi.riseproject.dev/simple",
            "complete multi-path coverage",
            "`report_incomplete`",
        ):
            self.assertIn(required, text)
        self.assertNotIn("RISEPROJECT_UPSTREAMING_APP_PRIVATE_KEY", text)
        self.assertNotIn("RISEPROJECT_UPSTREAMING_APP_CLIENT_ID", text)
        for trusted_boundary in (
            planner.get("pre-agent-steps", []),
            planner["jobs"]["safe_outputs"],
            planner["jobs"]["record"],
        ):
            self.assertNotIn("RISEPROJECT_APP_PRIVATE_KEY", str(trusted_boundary))

    def test_riscv_runner_token_comes_from_the_run_identity(self):
        for name in ("planner", "worker"):
            authored = source(name)
            server = authored["mcp-servers"]["rise-riscv-runner"]
            # The service checks that the audience is its own MCP endpoint.
            self.assertEqual(
                server["auth"], {"type": "github-oidc", "audience": server["url"]}
            )
            self.assertTrue(server["url"].endswith("/mcp"))
            self.assertNotIn("headers", server)
            self.assertNotIn("env", server)
            self.assertEqual(authored["permissions"]["id-token"], "write")
            self.assertNotIn("rise-riscv-runner", (WORKFLOWS / f"{name}.md").read_text()
                             .split("pre-agent-steps:", 1)[1].split("\npost-steps:", 1)[0])

    def test_worker_ssh_leaves_the_sandbox_only_towards_the_jumpbox(self):
        worker = source("worker")
        steps = {step.get("name"): step for step in worker["pre-agent-steps"] + worker["post-steps"]}
        start = steps["Start the jump forwarder"]["run"].split()
        self.assertEqual(start[:3], ["bash", "scripts/jump_forwarder.sh", "start"])
        jumpbox, port = start[3:]
        self.assertEqual(port, "2022")
        self.assertTrue(jumpbox.endswith(".pub.instances.scw.cloud"))
        stop = steps["Stop the jump forwarder"]
        self.assertEqual(stop["run"], f"bash scripts/jump_forwarder.sh stop {jumpbox}")
        self.assertEqual(stop["if"], "always()")
        # AWF gives the agent a hosts entry per attached container: the
        # sidecar answers to the jumpbox's name only when it carries it.
        args = worker["sandbox"]["agent"]["args"]
        attached = [args[i + 1] for i, arg in enumerate(args) if arg == "--topology-attach"]
        self.assertEqual(attached, ["awmg-mcpg", "porting-buildd", jumpbox])
        self.assertNotIn("jump_forwarder", (WORKFLOWS / "planner.md").read_text())

        script = (ROOT / "scripts/jump_forwarder.sh").read_text()
        self.assertIn("set -euo pipefail", script)
        for confinement in (
            'DOCKER-USER -s "$subnet" -j DROP',
            'DOCKER-USER -s "$subnet" -d "$address" -p tcp --dport "$port" -j RETURN',
            'INPUT -s "$subnet" -m conntrack --ctstate NEW -j DROP',
            "--cap-drop ALL", "--read-only", "--user 65534:65534",
            "--security-opt no-new-privileges", "--dns 127.0.0.1",
        ):
            self.assertIn(confinement, script)
        # The rules are in place before the container that they confine.
        self.assertLess(script.index('rules -I "$address" "$port"'), script.index("docker run -d"))
        # One pin for both uses of the image, so an update moves them together.
        self.assertIn(f'image={worker["mcp-servers"]["pi-web-access"]["container"]}\n', script)
        relay = (ROOT / "scripts/jump_forwarder.js").read_text()
        self.assertIn("net.connect({ host: target, port })", relay)
        self.assertIn("net.isIPv4(target)", relay)

    def test_completeness_gate_and_result_resolution_are_trusted(self):
        planner = source("planner")
        pre_steps = planner["jobs"]["safe_outputs"]["pre-steps"]
        gate = next(
            step
            for step in pre_steps
            if step.get("name") == "Require complete research before the plan is uploaded"
        )
        self.assertIn("python -m scripts.plan_gate", gate["run"])
        record = planner["jobs"]["record"]
        # A Result the safe outputs staged is recorded even when the agent
        # job failed after the session ended.
        self.assertEqual(record["if"], "${{ !cancelled() && needs.safe_outputs.result == 'success' && "
                                       "needs.safe_outputs.outputs.upload_artifact_count == '1' }}")
        record_text = str(record)
        self.assertIn("python -m scripts.run_result", record_text)
        self.assertIn("python -m scripts.artifact", record_text)
        self.assertIn("from scripts.plan_gate import validate", record_text)
        self.assertIn("porting-publication", record_text)

    def test_worker_and_planner_continue_controller_explicitly(self):
        expectations = {
            "worker": {"safe_outputs", "push"},
            "planner": {"safe_outputs", "record", "notify"},
        }
        for name, needs in expectations.items():
            continuation = source(name)["jobs"]["continuation"]
            self.assertEqual(set(continuation["needs"]), needs)
            self.assertEqual(continuation["if"], "always()")
            token = next(
                step for step in continuation["steps"] if step.get("id") == "control-token"
            )
            self.assertEqual(token["with"]["repositories"], "porting-agent")
            self.assertEqual(token["with"]["permission-contents"], "read")
            self.assertEqual(token["with"]["permission-actions"], "write")
            self.assertIn("gh workflow run controller.yml", str(continuation))

    def test_controller_has_artifact_and_schedule_fallback_and_scoped_destination_write(self):
        controller_text = (WORKFLOWS / "controller.yml").read_text()
        controller_workflow = workflow("controller.yml")
        triggers = controller_workflow.get("on", controller_workflow.get(True))
        self.assertEqual(
            set(triggers["workflow_run"]["workflows"]),
            {
                "Planner",
                "Worker",
                "Reproduction Image",
            },
        )
        # No workflow makes a remote effect for the controller any more: it
        # opens the development PR, writes the upstream branch and posts the
        # submission package itself, in the reconcile step.
        for removed in ("dev-pr.yml", "handoff.yml"):
            self.assertFalse((WORKFLOWS / removed).exists(), removed)
            self.assertNotIn(removed, controller_text)
        self.assertNotIn("collect_receipts", controller_text)
        self.assertNotIn("operation", controller_text.lower())
        # The tick collects the Results itself (``pipeline.inventory``).
        self.assertEqual(inventory.WORKFLOWS, ("planner.lock.yml", "worker.lock.yml"))
        self.assertNotIn("gh api", controller_text[controller_text.index("  tick:\n"):])
        # The tick launches the runs of the committed tasks itself.
        self.assertIn("launch.launch_all(", (ROOT / "pipeline/tick.py").read_text())
        self.assertNotIn("dispatcher", controller_text)
        # No workflow provisions the fork: the reconcile step does, with the
        # two App tokens it mints itself (each once) and no other token.
        self.assertFalse((WORKFLOWS / "provision.yml").exists())
        self.assertNotIn("provision.yml", controller_text)
        self.assertEqual(controller_text.count("secrets.RISEPROJECT_UPSTREAMING_APP_PRIVATE_KEY"), 1)
        steps = controller_workflow["jobs"]["tick"]["steps"]
        names = [step.get("name") for step in steps]
        reconcile = names.index("Tick")
        # The reconcile step posts the submission package with the control
        # App token of the job; no fork token and no workflow token is handed
        # to any step.
        self.assertFalse([step["name"] for step in steps
                          if any(name.startswith("UPSTREAMING_") and name.endswith("_TOKEN")
                                 for name in step.get("env", {}))])
        self.assertEqual(steps[reconcile]["env"]["GH_TOKEN"],
                         "${{ steps.control-token.outputs.token }}")
        for step in steps:
            for name, value in step.get("env", {}).items():
                if name.endswith("_TOKEN"):
                    self.assertNotIn("github.token", str(value), step["name"])
                    self.assertNotIn("secrets.GITHUB_TOKEN", str(value), step["name"])
        # The one App token of the job is minted once, before the step that
        # uses it: no second attempt, no retry step, and a failed mint fails
        # the job.
        mints = [step for step in steps
                 if str(step.get("uses", "")).startswith("actions/create-github-app-token@")]
        self.assertEqual([step["id"] for step in mints], ["control-token"])
        [mint] = mints
        self.assertLess(steps.index(mint), reconcile)
        self.assertNotIn("continue-on-error", mint)
        self.assertNotIn("if", mint)
        self.assertEqual(mint["with"]["repositories"], "porting-agent")
        self.assertNotIn("issue-token", controller_text)

if __name__ == "__main__":
    unittest.main()
