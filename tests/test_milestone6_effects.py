# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Milestone 6 destination intent, token, publication, PR, and CI contracts."""

import copy
import json
import unittest
from pathlib import Path

import yaml

import fork_push
import provisioning
import publisher

ROOT = Path(__file__).parents[1]
WORKFLOWS = ROOT / ".github/workflows"
NOW = "2026-11-22T05:00:00+00:00"


def workflow(name):
    return yaml.safe_load((WORKFLOWS / name).read_text())


def source(name):
    return yaml.safe_load((WORKFLOWS / f"{name}.md").read_text().split("---", 2)[1])


def fixtures():
    record = json.loads(
        (ROOT / "tests/fixtures/canary-m5-provisioning-state.json").read_text()
    )
    operation = json.loads(
        (ROOT / "tests/fixtures/canary-m5-provisioning-operation.json").read_text()
    )
    recovery = json.loads(
        (ROOT / "tests/fixtures/canary-recovery-operation.json").read_text()
    )
    project = json.loads((ROOT / "tests/fixtures/canary-m5-project.json").read_text())
    return record, operation, recovery, project


class TestDestinationTokenBoundaries(unittest.TestCase):
    def test_provisioning_creation_and_one_fork_tokens_are_separate(self):
        # The reconciler mints both itself: creation names no repository and
        # writes to none, and only the fork token can administer the fork.
        self.assertEqual(provisioning.CREATION_PERMISSIONS,
                         {"contents": "read", "repository_creation": "write"})
        self.assertEqual(provisioning.FORK_PERMISSIONS,
                         {"contents": "write", "workflows": "write", "actions": "write",
                          "administration": "write"})
        for job in workflow("controller.yml")["jobs"].values():
            for step in job.get("steps", []):
                text = str(step.get("env", {})) + str(step.get("with", {}))
                self.assertNotIn("secrets.GITHUB_TOKEN", text, step.get("name"))
                if "RISEPROJECT_UPSTREAMING_APP" in text:
                    self.assertNotIn("github.token", text, step.get("name"))

    def test_worker_model_boundary_has_no_destination_secret(self):
        worker = source("worker")
        for boundary in (
            worker["pre-agent-steps"],
            worker["jobs"].get("safe_outputs") or {},
        ):
            text = str(boundary)
            self.assertNotIn("${{ secrets.RISEPROJECT_UPSTREAMING_APP_PRIVATE_KEY }}", text)
            self.assertNotIn("${{ vars.RISEPROJECT_UPSTREAMING_APP_CLIENT_ID }}", text)
        push = worker["jobs"]["push"]
        token = next(step for step in push["steps"] if step.get("id") == "push-token")
        self.assertEqual(token["with"]["repositories"], "${{ steps.result.outputs.fork_name }}")
        self.assertEqual(token["with"]["owner"], "riseproject-upstreaming")

    def test_the_push_token_is_scoped_to_one_fork_and_contents_write(self):
        """The accepted risk of the push is bounded by its token: an
        installation token of the destination App, for exactly the one fork
        the trusted task names, with `contents: write` and, only when the
        pushed commits change a workflow file, `workflows: write`. It cannot
        reach the control repository (another owner) or an upstream
        repository (the App's installation is on `riseproject-upstreaming`
        only), and it is handed to the push step and the commit comment of
        the review loop, nothing else."""
        steps = source("worker")["jobs"]["push"]["steps"]
        token = next(step for step in steps if step.get("id") == "push-token")
        self.assertEqual(token["if"], "steps.result.outputs.push == 'true'")
        self.assertEqual(token["with"]["owner"], "riseproject-upstreaming")
        self.assertEqual(token["with"]["repositories"], "${{ steps.result.outputs.fork_name }}")
        self.assertEqual(token["with"]["client-id"],
                         "${{ vars.RISEPROJECT_UPSTREAMING_APP_CLIENT_ID }}")
        self.assertEqual(
            {k: v for k, v in token["with"].items() if k.startswith("permission-")},
            {"permission-contents": "write",
             "permission-workflows":
                 "${{ steps.result.outputs.workflows == 'true' && 'write' || '' }}"})
        users = [step.get("name") for step in steps
                 if "steps.push-token.outputs.token" in str(step.get("env") or {})]
        self.assertEqual(users, ["Push the worker's commits with a lease on the expected head",
                                 "Post the review loop summary on the pushed commit"])
        # The fork name comes from the check before any token, which reads it
        # from the trusted task and confirms the fork's id and owner.
        result = next(step for step in steps if step.get("id") == "result")
        self.assertIn("python -m fork_push prepare", result["run"])
        self.assertNotIn("UPSTREAMING_FORK_TOKEN", str(result.get("env") or {}))
        check = next(step for step in steps if step.get("id") == "check")
        self.assertNotIn("UPSTREAMING_FORK_TOKEN", str(check.get("env") or {}))


class TestPublicationAndPRContracts(unittest.TestCase):
    def test_a_task_without_the_recorded_fork_is_never_published(self):
        """A patch task always names the provisioned fork and its head: a task
        that names none is rejected before any token exists."""
        from tests.test_milestone5_worker import mbox, proposal, task

        task_value = task()
        patch = mbox()
        proposal_value = proposal(patch)
        record, _operation, _recovery, _project = fixtures()
        record = copy.deepcopy(record)
        record.update(
            phase="development",
            active_task=None,
            fork={
                "repository_id": 55,
                "name": "riseproject-upstreaming/ciso8601",
                "head_ref": "riscv64-dev",                 "head_sha": record["upstream"]["base_sha"],
                "pr_number": None,
            },
        )
        task_value["base_sha"] = record["upstream"]["base_sha"]
        task_value["fork"] = None
        task_value["fork_repository_id"] = None
        task_value["expected_head"] = None
        proposal_value["reconstruction_base"] = record["upstream"]["base_sha"]
        proposal_value["head"] = "c" * 40
        result = fork_push.prepare(
            record=record,
            task=task_value,
            proposal=proposal_value,
            bundle=None,
            work=Path(self.enterContext(__import__("tempfile").TemporaryDirectory())) / "w",
            fork_lookup=lambda _name: {
                "id": 55,
                "full_name": "riseproject-upstreaming/ciso8601",
                "archived": False,
            },
            observe_head=lambda: None,
        )
        self.assertFalse(result["push"])
        self.assertEqual(result["status"], "rejected")
        self.assertFalse(hasattr(fork_push, "bind_provisioned_task"))

    def test_destination_writes_have_no_policy_switch(self):
        """A patch task always writes the provisioned fork: the policy has no
        switch that defers destination writes, and no module reads one."""
        import schemas
        from common import load_policy
        current = load_policy()
        self.assertNotIn("destination_writes", current)
        with self.assertRaises(schemas.SchemaError):
            schemas.validate("policy", dict(current, destination_writes=False))
        for module in ROOT.glob("*.py"):
            with self.subTest(module=module.name):
                self.assertNotIn("destination_writes", module.read_text())

    def test_the_push_is_exact_head_leased_in_the_worker_run(self):
        self.assertEqual(
            publisher.lease_refspec("b" * 40, "a" * 40, "riscv64-dev"),
            ["--force-with-lease=refs/heads/riscv64-dev:" + "a" * 40,
             "b" * 40 + ":refs/heads/riscv64-dev"],
        )
        self.assertFalse((WORKFLOWS / "publish-retry.yml").exists())
        worker = (WORKFLOWS / "worker.md").read_text()
        for command in ("python -m run_result", "python -m fork_push prepare",
                        "python -m fork_push push", "python -m fork_push check"):
            self.assertIn(command, worker)
        self.assertLess(worker.index("python -m fork_push push"),
                        worker.index("python -m fork_push check"))

    def test_the_controller_opens_the_development_pr_itself(self):
        """No workflow of its own opens the development PR or writes the
        upstream branch: the reconcile step of the controller makes the
        call (`effects.run`), so there is nothing to launch and no receipt
        to collect."""
        import dev_pr
        import effects

        for removed in ("dev-pr.yml", "handoff.yml", "provision.yml", "publish-retry.yml"):
            self.assertFalse((WORKFLOWS / removed).exists(), removed)
        controller = workflow("controller.yml")
        triggers = controller.get("on", controller.get(True))
        self.assertEqual(triggers["workflow_run"]["workflows"],
                         ["Planner", "Worker", "Reproduction Image"])
        # The development PR is opened in the states that publish a head,
        # with a token of the one fork that the pass mints.
        self.assertEqual(set(dev_pr.OPEN_STATES),
                         {"development.agent_running", "development.waiting_ci",
                          "development.fix_needed"})
        self.assertEqual(effects.FORK_PERMISSIONS,
                         {"contents": "write", "workflows": "write", "pull_requests": "write",
                          "actions": "write"})
        minted = []
        token = effects._once(lambda permissions, repositories: minted.append(
            (permissions, repositories)) or "t", "riseproject-upstreaming/ciso8601")
        self.assertEqual(minted, [])
        self.assertEqual((token(), token()), ("t", "t"))
        self.assertEqual(minted, [(effects.FORK_PERMISSIONS, ["ciso8601"])])

    def test_the_controller_collects_no_receipt_and_launches_no_effect_workflow(self):
        text = (WORKFLOWS / "controller.yml").read_text()
        # The fork, the development PR, the upstream branch and the package
        # are made by the reconcile step itself: nothing of them is launched,
        # and they leave no receipt to collect.
        for removed in ("porting-provisioning", "provision_requests", "provision.yml",
                        "provision-runs", "Fork Provisioning", "porting-development-pr",
                        "dev_pr_requests", "handoff_requests", "dev-pr.yml", "handoff.yml",
                        "collect_receipts", "--development-prs", "--ci-reruns", "--handoffs",
                        "--handoff-runs", "--development-pr-runs", "publish-retry",
                        "proposal_publications"):
            self.assertNotIn(removed, text, removed)
        steps = workflow("controller.yml")["jobs"]["reconcile"]["steps"]
        names = [step.get("name") for step in steps]
        # The issue token of the package comment is minted once, before the
        # reconcile step, and a failed mint fails the job: no second attempt
        # and no `continue-on-error`.
        [mint] = [step for step in steps if step.get("id") == "issue-token"]
        self.assertNotIn("continue-on-error", mint)
        self.assertEqual(mint["if"], "steps.policy.outputs.read_only == 'false'")
        self.assertEqual({k: v for k, v in mint["with"].items() if k.startswith("permission-")},
                         {"permission-contents": "read", "permission-issues": "write"})
        self.assertFalse([step for step in steps
                          if "issue-token" in str(step.get("id") or "") and step is not mint])
        self.assertFalse([name for name in names if "issue-token" in str(name)
                          and name != mint["name"]])
        reconcile = next(step for step in steps
                         if step.get("name") == "Reconcile deterministic state locally")
        self.assertLess(steps.index(mint), steps.index(reconcile))
        self.assertEqual(reconcile["env"]["UPSTREAMING_ISSUE_TOKEN"],
                         "${{ steps.issue-token.outputs.token }}")
        self.assertNotIn("continue-on-error", reconcile)
        # Every later use of the issue token names that one mint.
        self.assertNotIn("issue-token-retry", text)

if __name__ == "__main__":
    unittest.main()
