# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Milestone 6 destination intent, token, publication, PR, and CI contracts."""

import copy
import json
import unittest
from datetime import datetime
from pathlib import Path

import yaml

import capacity
import controller
import engine
import fork_push
import publisher
from tests.helpers import policy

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


class TestStoredProvisioningIntent(unittest.TestCase):
    def tick(self, record, operation, recovery, project):
        issue = {
            "id": record["tracking_issue"]["id"],
            "number": 1,
            "title": "[upstreaming] ciso8601 riscv64 wheel support",
            "body": record["tracking_issue"]["description"],
            "labels": [{"name": "upstreaming-request"}],
        }
        return controller.tick(
            contributions={"c": record},
            operations={
                operation["operation_id"]: operation,
                recovery["operation_id"]: recovery,
            },
            consumed={},
            projects={project["project_id"]: project},
            policy=policy(read_only=False),
            inputs=controller.Inputs(
                now=datetime.fromisoformat(NOW),
                pressure=capacity.Pressure(ok=True),
                tracking_issues={1: issue},
            ),
        )

    def test_an_existing_planned_operation_is_closed_and_never_launched(self):
        stored, operation, recovery, project = fixtures()
        # The record was stored in `provisioning.idle` with the planned
        # operation a workflow would run. It is read as `queued.idle`; the
        # operation, which no workflow runs any more, is closed as failed and
        # released, and the controller provisions the fork itself.
        self.assertEqual(engine.state_key(stored), "provisioning.idle")
        record = engine.with_defaults(stored)[0]
        self.assertEqual((engine.state_key(record), record["active_operation_id"]),
                         ("queued.idle", operation["operation_id"]))
        result = self.tick(record, operation, recovery, project)
        self.assertNotIn("provision_requests", result.report)
        self.assertEqual(
            result.report["provisioning"],
            [{
                "contribution": record["contribution_id"],
                "operation_id": operation["operation_id"],
                "closed": "no workflow provisions the fork",
            }],
        )
        [staged] = [
            value for kind, value in result.staged
            if kind == "operations" and value["operation_id"] == operation["operation_id"]
        ]
        self.assertEqual(staged["status"], "failed")
        self.assertEqual(result.report["selected"], [])
        self.assertEqual([value["kind"] for kind, value in result.staged if kind == "events"],
                         ["begin_provisioning"])
        final = [value for kind, value in result.staged if kind == "contributions"][-1]
        self.assertEqual((engine.state_key(final), final["active_operation_id"]),
                         ("queued.provisioning", None))
        # Nothing of it is planned again in a later tick.
        later = self.tick(final, staged, recovery, project)
        self.assertEqual(later.staged, [])


class TestDestinationTokenBoundaries(unittest.TestCase):
    def test_provisioning_creation_and_one_fork_tokens_are_separate(self):
        steps = workflow("controller.yml")["jobs"]["reconcile"]["steps"]
        by_id = {step["id"]: step for step in steps if "id" in step}
        for creator in (by_id["creation-token"], by_id["creation-token-retry"]):
            self.assertEqual(creator["with"]["owner"], "riseproject-upstreaming")
            self.assertNotIn("repositories", creator["with"])
            self.assertEqual(
                creator["env"]["INPUT_PERMISSION-REPOSITORY-CREATION"], "write"
            )
            self.assertEqual(creator["with"]["permission-contents"], "read")
            # Minted only for a fork that does not exist yet.
            self.assertIn("steps.provision.outputs.create == 'true'", creator["if"])
        for fork in (by_id["fork-token"], by_id["fork-token-retry"]):
            self.assertEqual(fork["with"]["repositories"],
                             "${{ steps.provision.outputs.fork_name }}")
            self.assertEqual(fork["with"]["permission-administration"], "write")
            self.assertEqual(fork["with"]["permission-actions"], "write")
            self.assertEqual(fork["with"]["permission-contents"], "write")
            self.assertEqual(fork["with"]["permission-workflows"], "write")
            self.assertNotIn("INPUT_PERMISSION-REPOSITORY-CREATION", str(fork))

    def test_a_failed_mint_is_retried_reported_and_never_replaced(self):
        steps = workflow("controller.yml")["jobs"]["reconcile"]["steps"]
        by_id = {step["id"]: step for step in steps if "id" in step}
        names = [step.get("name") for step in steps]
        for mint, user, variable in (
                ("creation-token", "Create the fork and wait until it answers",
                 "UPSTREAMING_CREATION_TOKEN"),
                ("fork-token", "Set up the fork and create the development branch",
                 "UPSTREAMING_FORK_TOKEN")):
            first, retry = by_id[mint], by_id[f"{mint}-retry"]
            # Neither mint fails the controller: the step that needs the
            # token finds none and ends the pass with a temporary failure.
            self.assertIs(first["continue-on-error"], True)
            self.assertIs(retry["continue-on-error"], True)
            self.assertIn(f"steps.{mint}.outcome == 'failure'", retry["if"])
            self.assertEqual({k: v for k, v in retry.items() if k not in ("id", "if", "name")},
                             {k: v for k, v in first.items() if k not in ("id", "if", "name")})
            report = steps[names.index(f"Report the App token mint for {mint}")]
            self.assertEqual(report["if"], f"always() && steps.{mint}.outcome == 'failure'")
            self.assertIn("::error title=App token::", report["run"])
            self.assertIn("the workflow token is never used in its place", report["run"])
            using = steps[names.index(user)]
            self.assertEqual(using["env"][variable],
                             f"${{{{ steps.{mint}.outputs.token || steps.{mint}-retry.outputs.token }}}}")
            self.assertNotIn("continue-on-error", using)
            self.assertLess(names.index(report["name"]), names.index(user))
        for step in steps:
            text = str(step.get("env", {})) + str(step.get("with", {}))
            self.assertNotIn("secrets.GITHUB_TOKEN", text, step.get("name"))
            if any(key.startswith("UPSTREAMING_") for key in step.get("env", {})):
                self.assertNotIn("github.token", text, step.get("name"))

    def test_the_pass_runs_before_the_reconcile_step_that_folds_it(self):
        steps = workflow("controller.yml")["jobs"]["reconcile"]["steps"]
        names = [step.get("name") for step in steps]
        order = [names.index(name) for name in (
            "Select the request whose fork is due",
            "Create the fork and wait until it answers",
            "Set up the fork and create the development branch",
            "Reconcile deterministic state locally")]
        self.assertEqual(order, sorted(order))
        select, create, initialize, reconcile = (steps[i] for i in order)
        self.assertEqual(select["id"], "provision")
        self.assertEqual(select["if"], "steps.policy.outputs.read_only == 'false'")
        self.assertIn("python -m fork_setup select --dir provisioning", select["run"])
        self.assertNotIn("UPSTREAMING_", str(select["env"]))
        self.assertEqual(create["id"], "fork")
        self.assertEqual(create["if"], "steps.provision.outputs.proceed == 'true' && "
                                       "steps.provision.outputs.create == 'true'")
        self.assertIn("python -m fork_setup create --dir provisioning", create["run"])
        self.assertEqual(initialize["if"],
                         "steps.provision.outputs.proceed == 'true' && "
                         "(steps.provision.outputs.create != 'true' || "
                         "steps.fork.outputs.proceed == 'true')")
        self.assertIn("python -m fork_setup initialize --dir provisioning", initialize["run"])
        self.assertIn("--provision provisioning/outcome.json", reconcile["run"])
        for name in ("--provisions", "--provision-runs"):
            self.assertNotIn(name, reconcile["run"])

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
            active_operation_id=None,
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

    def test_development_pr_is_same_fork_and_continuations_are_explicit(self):
        dev = workflow("dev-pr.yml")
        self.assertEqual(dev["concurrency"]["group"], "porting-fork-writer-${{ inputs.fork }}")
        create_text = str(dev["jobs"]["create"])
        self.assertIn("python -m dev_pr", create_text)
        self.assertFalse((WORKFLOWS / "provision.yml").exists())
        continuation = dev["jobs"]["continuation"]
        self.assertEqual(continuation["if"], "always()")
        self.assertIn("gh workflow run controller.yml", str(continuation))

    def test_controller_collects_receipts_and_launches_only_durable_requests(self):
        text = (WORKFLOWS / "controller.yml").read_text()
        for required in (
            "porting-development-pr",
            "dev_pr_requests",
        ):
            self.assertIn(required, text)
        # The fork is provisioned by the controller itself: nothing of it is
        # launched, and it leaves no receipt to collect.
        for removed in ("porting-provisioning", "provision_requests", "provision.yml",
                        "provision-runs", "Fork Provisioning"):
            self.assertNotIn(removed, text)
        self.assertNotIn("publish-retry", text)
        self.assertIn("gh workflow run dev-pr.yml", text)
        self.assertNotIn("proposal_publications", text)


if __name__ == "__main__":
    unittest.main()
