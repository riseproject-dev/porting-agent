# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Properties of the workflows that no other check enforces: the token and
secret rules of AGENTS.md, the wiring between the workflows and the Python
they run, and what a recompile of the generated locks must keep.

Each test states a property, not how a step is written: steps are found by
what they run or use, never by their name, and a reworded step or a
reordered argument list passes."""

import hashlib
import json
import re
import subprocess
import unittest
from pathlib import Path

import jsonschema
import yaml

from pipeline import provisioning, worker_report
from pipeline.steps import decide
from scripts import artifact

ROOT = Path(__file__).parents[1]
WORKFLOWS = ROOT / ".github/workflows"
AGENTS = ("planner", "worker")
# The actor of the control App, and of the fork organization's App.
CONTROL_OWNER, CONTROL_REPOSITORY = "riseproject-dev", "porting-agent"
FORK_OWNER = "riseproject-upstreaming"
FIRST_PARTY = "ghcr.io/riseproject-dev/"
FORK_KEY = "secrets.RISEPROJECT_UPSTREAMING_APP_PRIVATE_KEY"
READ_ONLY_GUARD = "steps.policy.outputs.read_only == 'false'"
# Expressions an attacker controls: never interpolated into a script.
UNTRUSTED = re.compile(r"\$\{\{[^}]*\b(inputs\.|github\.event\.(comment|issue|pull_request|review)|"
                       r"github\.head_ref)")


def workflow(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text())


def source(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / f"{name}.md").read_text().split("---", 2)[1])


def prompt(name: str) -> str:
    return " ".join((WORKFLOWS / f"{name}.md").read_text().split("---", 2)[2].split())


def triggers(data: dict) -> dict:
    # YAML 1.1 reads the key `on` as True.
    return data.get("on", data.get(True))


def authored() -> list[tuple[str, dict]]:
    """Every workflow a human writes: the plain workflows and the sources of
    the generated locks."""
    plain = [(p.name, workflow(p.name)) for p in sorted(WORKFLOWS.glob("*.yml"))
             if not p.name.endswith(".lock.yml")]
    return plain + [(f"{name}.md", source(name)) for name in AGENTS]


def walk(value):
    """Every mapping in ``value``, depth first."""
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from walk(child)
    elif isinstance(value, list):
        for child in value:
            yield from walk(child)


def run_scripts(value):
    for node in walk(value):
        if isinstance(node.get("run"), str):
            yield node["run"]


def running(steps: list[dict], needle: str) -> list[dict]:
    return [s for s in steps if needle in (s.get("run") or "")]


def using(steps: list[dict], action: str) -> list[dict]:
    return [s for s in steps if str(s.get("uses", "")).startswith(f"{action}@")]


def mints(steps: list[dict]) -> list[dict]:
    return using(steps, "actions/create-github-app-token")


def token_of(step: dict) -> str:
    return "${{ steps." + step["id"] + ".outputs.token }}"


def code(text: str) -> str:
    """``text`` without its comment lines."""
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


def controller_jobs() -> dict:
    return workflow("controller.yml")["jobs"]


def tick_step() -> dict:
    [step] = running(controller_jobs()["tick"]["steps"], "python -m pipeline tick")
    return step


def gateway_config(lock_text: str) -> dict:
    """The MCP gateway configuration a generated lock pipes into the gateway."""
    match = re.search(
        r'<< (GH_AW_MCP_CONFIG_\w+_EOF) \| "\$GH_AW_NODE" '
        r'"\$\{RUNNER_TEMP\}/gh-aw/actions/start_mcp_gateway\.cjs"\n'
        r"(.*?)\n\s*\1\n",
        lock_text,
        re.S,
    )
    assert match is not None
    # The heredoc is shell-expanded: a backslash before `$` is dropped, and the port is bare.
    return json.loads(match.group(2).replace("\\$", "$").replace("$MCP_GATEWAY_PORT", "8080"))


class TestEveryWorkflow(unittest.TestCase):
    def test_every_action_is_pinned_by_commit(self):
        for name, data in authored():
            for node in walk(data):
                uses = node.get("uses")
                if not isinstance(uses, str) or uses.startswith(("./", "docker://")):
                    continue
                with self.subTest(workflow=name, uses=uses):
                    self.assertRegex(uses, r"@[0-9a-f]{40}$")

    def test_no_script_interpolates_untrusted_input(self):
        """An input, a comment, an issue or a branch name reaches a script
        through the environment only, never spliced into its text."""
        for name, data in authored():
            for script in run_scripts(data):
                with self.subTest(workflow=name):
                    self.assertIsNone(UNTRUSTED.search(script), script[:200])

    def test_authored_python_invocations_use_uv(self):
        """Python runs in the locked environment; only the standard-library
        task resolution of the agent workflows runs on the runner's python3."""
        for name, data in authored():
            for script in run_scripts(data):
                joined = script.replace("\\\n", " ")
                for direct in re.finditer(r"(?:^|[\n;&|])\s*(python(?:3)?(?:\s|$)[^\n]*)", joined):
                    with self.subTest(workflow=name, command=direct.group(1)):
                        self.assertIn(name, ("worker.md", "planner.md"))
                        self.assertRegex(direct.group(1).strip(), r"^python3 -m scripts\.task_file resolve ")

    def test_only_the_controller_is_launched_by_a_workflow(self):
        for path in WORKFLOWS.iterdir():
            launches = set(re.findall(r"gh workflow run ([A-Za-z0-9_.-]+)", code(path.read_text())))
            with self.subTest(workflow=path.name):
                self.assertLessEqual(launches, {"controller.yml"})

    def test_the_fork_app_key_reaches_only_the_controller_tick_and_the_worker_push(self):
        holders = {path.name for path in WORKFLOWS.iterdir() if FORK_KEY in code(path.read_text())}
        self.assertLessEqual(holders, {"controller.yml", "worker.md", "worker.lock.yml"})
        for job_name, job in controller_jobs().items():
            steps = [s for s in job.get("steps", []) if FORK_KEY in str(s)]
            with self.subTest(job=job_name):
                self.assertEqual(steps, [tick_step()] if job_name == "tick" else [])
        worker = source("worker")
        for name, part in (("pre-agent-steps", worker["pre-agent-steps"]),
                           ("post-steps", worker["post-steps"]),
                           ("agent", workflow("worker.lock.yml")["jobs"]["agent"]),
                           ("safe_outputs", workflow("worker.lock.yml")["jobs"]["safe_outputs"])):
            with self.subTest(part=name):
                self.assertNotIn(FORK_KEY, str(part))


class TestControllerTriggers(unittest.TestCase):
    def test_a_change_of_the_intake_label_alone_wakes_it(self):
        self.assertEqual(set(triggers(workflow("controller.yml"))["issues"]["types"]),
                         {"labeled", "unlabeled"})
        condition = " ".join(controller_jobs()["filter"]["if"].split())
        self.assertIn("github.event.label.name == 'upstreaming-request'", condition)
        self.assertNotIn("github.event.issue.labels", condition)

    def test_the_end_of_every_run_it_waits_for_wakes_it(self):
        """The workflow_run trigger names the workflows by their `name`: a
        renamed planner, worker or image workflow would stop the chain."""
        on = triggers(workflow("controller.yml"))
        names = {source(n)["name"] for n in AGENTS} | {workflow("image.yml")["name"]}
        self.assertEqual(set(on["workflow_run"]["workflows"]), names)
        self.assertEqual(on["workflow_run"]["types"], ["completed"])
        self.assertTrue(on["schedule"], "a schedule is the fallback of a lost event")
        self.assertIn("workflow_run", controller_jobs()["filter"]["if"])

    def test_a_state_commit_or_a_change_of_the_code_wakes_it(self):
        push = triggers(workflow("controller.yml"))["push"]
        self.assertEqual(push["branches"], ["main"])
        # A migration commit may remove a migration and change no state.
        for path in ("pipeline/**", "scripts/**", ".state/**", "migrations/**",
                     ".github/workflows/**"):
            self.assertIn(path, push["paths"])
        self.assertIn("github.event_name == 'push'", controller_jobs()["filter"]["if"])
        self.assertFalse((triggers(workflow("controller.yml"))["workflow_dispatch"] or {}).get("inputs"))


class TestControllerJobs(unittest.TestCase):
    def test_the_state_jobs_check_out_main_without_credentials(self):
        for job_name in ("migrate", "tick"):
            [checkout] = using(controller_jobs()[job_name]["steps"], "actions/checkout")
            with self.subTest(job=job_name):
                self.assertEqual(checkout["with"]["ref"], "main")
                self.assertIs(checkout["with"]["persist-credentials"], False)

    def test_one_job_writes_the_state_at_a_time(self):
        jobs = controller_jobs()
        groups = {name: jobs[name]["concurrency"] for name in ("migrate", "tick")}
        self.assertEqual(groups["migrate"], groups["tick"])
        self.assertIs(groups["tick"]["cancel-in-progress"], False)
        self.assertEqual({jobs[n]["environment"] for n in groups}, {"state"})
        self.assertNotIn("concurrency", workflow("controller.yml"))

    def test_a_command_is_acknowledged_without_waiting_for_a_tick(self):
        job = controller_jobs()["acknowledge-command"]
        self.assertNotIn("needs", job)
        self.assertNotIn("concurrency", job)
        self.assertIn("github.event_name == 'issue_comment'", job["if"])
        self.assertIn("github.event.issue.pull_request == null", job["if"])

    def test_the_tick_commits_and_a_step_of_its_own_pushes_it_as_a_fast_forward(self):
        steps = controller_jobs()["tick"]["steps"]
        [push] = running(steps, "python -m pipeline push")
        self.assertGreater(steps.index(push), steps.index(tick_step()))
        self.assertIn(READ_ONLY_GUARD, push["if"])
        self.assertEqual(push["env"]["GH_TOKEN"], token_of(mints(steps)[0]))
        self.assertIn('python -m pipeline push "$sha"', push["run"])
        self.assertNotRegex(push["run"], r"--force|\s\+\S+:refs/")
        subprocess.run(["bash", "-n"], input=push["run"].encode(), check=True)
        # The push of the state starts the next tick: nothing else launches one.
        self.assertFalse(running(steps, "gh workflow run"))

    def test_the_receipts_are_kept_whatever_the_tick_did(self):
        [upload] = using(controller_jobs()["tick"]["steps"], "actions/upload-artifact")
        self.assertEqual(upload["if"], "always()")
        self.assertIn("report.json", upload["with"]["path"].split())

    def test_the_tick_job_outlasts_the_wait_for_a_fork(self):
        bound = int(controller_jobs()["tick"]["timeout-minutes"]) * 60
        # The reads of every contribution come on top of the wait.
        self.assertGreaterEqual(bound, provisioning.FORK_WAIT_SECONDS * 3)
        # The control App token of the job, which pushes the state, lives one hour.
        self.assertLess(bound, 3600)

    def test_a_run_that_migrated_the_state_pushes_its_commit_and_does_not_tick(self):
        """The migration commit is made in the checkout and pushed by a step
        of its own, like the state commit of the tick; the push starts the
        run that reads the migrated state."""
        jobs = controller_jobs()
        job, tick = jobs["migrate"], jobs["tick"]
        self.assertEqual(tick["needs"], "migrate")
        output = re.fullmatch(r"\$\{\{ steps\.([a-z-]+)\.outputs\.migrated \}\}",
                              job["outputs"]["migrated"])
        self.assertIsNotNone(output)
        self.assertIn("needs.migrate.outputs.migrated != 'true'", tick["if"])
        self.assertEqual(job["permissions"], {"contents": "read"})
        steps = job["steps"]
        [migrate] = [s for s in running(steps, "python -m pipeline migrate")
                     if "--pending" not in s["run"]]
        self.assertEqual(migrate["id"], output.group(1))
        self.assertNotIn("if", migrate)
        self.assertNotIn("--push", migrate["run"])
        subprocess.run(["bash", "-n"], input=migrate["run"].encode(), check=True)
        # The token is minted only when a migration is pending, before it.
        [mint] = mints(steps)
        self.assertIn("pending", mint["if"])
        self.assertLess(steps.index(mint), steps.index(migrate))
        self.assertEqual(migrate["env"]["GH_TOKEN"], token_of(mint))
        [push] = running(steps, "python -m pipeline push")
        self.assertGreater(steps.index(push), steps.index(migrate))
        self.assertIn(READ_ONLY_GUARD, push["if"])
        self.assertIn(f"steps.{migrate['id']}.outputs.migrated == 'true'", push["if"])
        self.assertEqual(push["env"]["GH_TOKEN"], token_of(mint))
        self.assertIn('python -m pipeline push "$sha"', push["run"])
        self.assertNotRegex(push["run"], r"--force|\s\+\S+:refs/")
        subprocess.run(["bash", "-n"], input=push["run"].encode(), check=True)
        # The push starts the next run: nothing else launches one.
        self.assertFalse(running(steps, "gh workflow run"))
        self.assertFalse(running(tick["steps"], "pipeline migrate"))


class TestControllerTokens(unittest.TestCase):
    """Each job mints one token of the control App, once, and every step that
    needs a token uses it. A failed mint fails the job, and the workflow
    token is never used in its place (AGENTS.md)."""

    def test_each_job_mints_one_token_once(self):
        for job_name, job in controller_jobs().items():
            steps = job.get("steps", [])
            found = mints(steps)
            if job_name == "filter":
                self.assertEqual(found, [])
                continue
            with self.subTest(job=job_name):
                [mint] = found
                self.assertNotIn("continue-on-error", mint)
                self.assertNotIn("retry", json.dumps(steps).lower())
                self.assertEqual(mint["with"]["owner"], CONTROL_OWNER)
                self.assertEqual(mint["with"]["repositories"], CONTROL_REPOSITORY)
                refs = set(re.findall(r"steps\.([a-z-]+)\.outputs\.(?:token|app-slug)", json.dumps(steps)))
                self.assertEqual(refs, {mint["id"]})

    def test_no_step_uses_the_workflow_token(self):
        text = code((WORKFLOWS / "controller.yml").read_text())
        self.assertNotIn("github.token", text)
        self.assertNotIn("secrets.GITHUB_TOKEN", text)

    def test_the_reconcile_token_writes_only_when_the_policy_allows(self):
        steps = controller_jobs()["tick"]["steps"]
        [mint] = mints(steps)
        self.assertNotIn("if", mint)
        [policy] = [s for s in steps if s.get("id") == "policy"]
        self.assertLess(steps.index(policy), steps.index(mint))
        permissions = {k: v for k, v in mint["with"].items() if k.startswith("permission-")}
        self.assertTrue(permissions)
        for key, value in permissions.items():
            with self.subTest(permission=key):
                self.assertIn(READ_ONLY_GUARD, value)
        # Under a read-only policy, the job has no write permission of its own.
        self.assertEqual(set(controller_jobs()["tick"]["permissions"].values()), {"read"})

    def test_every_step_of_the_reconcile_job_reads_with_its_token(self):
        steps = controller_jobs()["tick"]["steps"]
        [mint] = mints(steps)
        users = [s for s in steps if "GH_TOKEN" in (s.get("env") or {})]
        self.assertIn(tick_step(), users)
        for step in users:
            with self.subTest(step=step.get("name")):
                self.assertEqual(step["env"]["GH_TOKEN"], token_of(mint))
                self.assertGreater(steps.index(step), steps.index(mint))

    def test_the_tick_alone_holds_the_fork_app_credentials_and_only_to_write(self):
        """The tick mints the tokens of the fork organization's App itself
        (`app_token`), and is given its credentials only when the policy
        allows writes. A failed mint fails the step, and the run."""
        step = tick_step()
        credentials = {k: v for k, v in step["env"].items() if k.startswith("RISEPROJECT_UPSTREAMING_APP")}
        self.assertEqual(set(credentials), {"RISEPROJECT_UPSTREAMING_APP_CLIENT_ID",
                                            "RISEPROJECT_UPSTREAMING_APP_PRIVATE_KEY"})
        for value in credentials.values():
            self.assertIn(READ_ONLY_GUARD, value)
        self.assertNotIn("continue-on-error", step)


class TestAgentWorkflows(unittest.TestCase):
    """The planner and the worker: what the agent may reach, and what the
    trusted steps around it check."""

    def test_the_agent_runs_inside_awf_with_its_shell(self):
        for name in AGENTS:
            with self.subTest(workflow=name):
                self.assertEqual(source(name)["sandbox"]["agent"]["id"], "awf")
                step = next(s for s in workflow(f"{name}.lock.yml")["jobs"]["agent"]["steps"]
                            if s.get("id") == "agentic_execution")
                policy = json.loads(step["env"]["GH_AW_PI_TOOL_POLICY"])
                self.assertIn("*", policy["bash"])
                self.assertIn("awf --config", step["run"])

    def test_the_agent_job_writes_nothing_with_its_token(self):
        for name in AGENTS:
            with self.subTest(workflow=name):
                permissions = source(name)["permissions"]
                self.assertEqual({k: v for k, v in permissions.items() if v != "read"},
                                 {"id-token": "write"})
                self.assertFalse(source(name)["safe-outputs"]["report-failure-as-issue"])

    def test_the_agent_reads_github_only_through_a_read_only_server(self):
        for name in AGENTS:
            with self.subTest(workflow=name):
                src = source(name)
                self.assertIs(src["tools"]["github"], False)
                github = [s for n, s in src["mcp-servers"].items() if n.startswith("github")]
                self.assertTrue(github)
                for server in github:
                    self.assertEqual(server["env"]["GITHUB_READ_ONLY"], "1")
                    self.assertTrue(server["required"])

    def test_no_server_of_an_agent_has_an_integrity_guard(self):
        """gh-aw's default `github` server raises the agent's required
        integrity on its first read and then denies the agent its own
        unlabeled safe outputs."""
        for name in AGENTS:
            with self.subTest(workflow=name):
                text = (WORKFLOWS / f"{name}.lock.yml").read_text()
                servers = gateway_config(text)["mcpServers"]
                self.assertNotIn("github", servers)
                self.assertIn("safeoutputs", servers)
                for server, config in servers.items():
                    policies = json.dumps(config.get("guard-policies") or {})
                    self.assertNotIn("allow-only", policies, server)
                    self.assertNotIn("min-integrity", policies, server)

    def test_every_extension_and_server_the_agent_runs_is_pinned(self):
        for name in AGENTS:
            src = source(name)
            for extension in src["engine"]["extensions"]:
                with self.subTest(workflow=name, extension=extension):
                    self.assertRegex(extension, r"@\d+\.\d+\.\d+$")
            for server_name, server in src["mcp-servers"].items():
                with self.subTest(workflow=name, server=server_name):
                    # A first-party image follows its own releases.
                    if "container" in server and not server["container"].startswith(FIRST_PARTY):
                        self.assertRegex(server["container"], r"(@sha256:[0-9a-f]{64}|:v?\d+\.\d+\.\d+)$")
                    for arg in server.get("entrypointArgs", []):
                        if not arg.startswith("-"):
                            self.assertRegex(arg, r"@\d+\.\d+\.\d+$")

    def test_the_network_of_the_agent_is_an_explicit_list(self):
        for name in AGENTS:
            with self.subTest(workflow=name):
                allowed = source(name)["network"]["allowed"]
                self.assertTrue(allowed)
                self.assertFalse([entry for entry in allowed if "*" in entry])

    def test_the_model_is_reached_by_oidc_and_the_agent_cannot_mint_it(self):
        for name in AGENTS:
            with self.subTest(workflow=name):
                src = source(name)
                self.assertEqual(src["engine"]["auth"]["type"], "github-oidc")
                lock = (WORKFLOWS / f"{name}.lock.yml").read_text()
                self.assertNotIn("secrets.GEMINI_API_KEY", lock)
                step = next(s for s in workflow(f"{name}.lock.yml")["jobs"]["agent"]["steps"]
                            if s.get("id") == "agentic_execution")
                self.assertNotIn("GEMINI_API_KEY", step["env"])
                for variable in ("GEMINI_API_KEY", "ACTIONS_ID_TOKEN_REQUEST_TOKEN",
                                 "ACTIONS_ID_TOKEN_REQUEST_URL"):
                    self.assertIn(f"--exclude-env {variable}", step["run"])
                self.assertNotIn("--enable-dind", step["run"])

    def test_a_run_is_named_by_its_task_and_resolves_it_from_its_task_file(self):
        """The controller finds the run of a task by its name
        (`tasks.run_name`), and the trusted pre-agent step resolves the task
        from the dispatch inputs before anything reads it."""
        from pipeline import tasks

        self.assertEqual(tasks.run_name("k"), "k")
        for name in AGENTS:
            with self.subTest(workflow=name):
                src = source(name)
                inputs = triggers(src)["workflow_dispatch"]["inputs"]
                self.assertEqual(set(inputs), {"contribution_id", "task_id", "revision", "task_file"})
                self.assertTrue(all(i["required"] for i in inputs.values()))
                self.assertEqual(src["run-name"], "${{ inputs.task_id }}")
                text = (WORKFLOWS / f"{name}.md").read_text()
                resolve = text.index("python3 -m scripts.task_file resolve")
                self.assertLess(resolve, text.index("task=/tmp/gh-aw/agent/task.json"))

    def test_the_pre_agent_steps_verify_the_digest_of_what_they_fetch(self):
        """The history (both agents) and the plan (worker) are checked
        against the digest the task file pins, and only their evidence id is
        printed."""
        for name, files in (("planner", ("history",)), ("worker", ("history", "plan"))):
            scripts = "\n".join(s.get("run", "") for s in source(name)["pre-agent-steps"])
            for kind in files:
                with self.subTest(workflow=name, file=kind):
                    self.assertRegex(scripts, rf"sha256sum /tmp/gh-aw/agent/{kind}\.json")
                    self.assertNotIn(f"cat /tmp/gh-aw/agent/{kind}.json", scripts)

    def test_the_agent_checks_out_the_whole_control_repository(self):
        """`.state/` and `skills/` are in the agent's working directory."""
        for name in AGENTS:
            with self.subTest(workflow=name):
                [checkout] = using(workflow(f"{name}.lock.yml")["jobs"]["agent"]["steps"],
                                   "actions/checkout")
                self.assertNotIn("sparse-checkout", checkout.get("with") or {})
                self.assertNotIn("path", checkout.get("with") or {})

    def test_workflow_commands_are_suspended_around_the_agent(self):
        worker = source("worker")
        [suspend] = running(worker["pre-agent-steps"], "::stop-commands::")
        self.assertIn("openssl rand", suspend["run"])
        token = token_of(suspend)
        [resume] = [s for s in worker["post-steps"] if token in json.dumps(s)]
        self.assertEqual(resume["if"], "always()")

    def test_the_jobs_after_a_failed_agent_hand_its_result_over(self):
        """Their compiled condition is one whole expression: text outside
        `${{ }}` (such as the newline of a folded scalar) would make it a
        non-empty string, always true."""
        for name, jobs in (("planner", ("record", "notify")), ("worker", ("push",))):
            lock = workflow(f"{name}.lock.yml")
            for job in jobs:
                with self.subTest(workflow=name, job=job):
                    condition = lock["jobs"][job]["if"]
                    self.assertTrue(condition.startswith("${{ !cancelled() && "), condition)
                    self.assertTrue(condition.endswith(" }}"), repr(condition))
                    self.assertEqual(condition.count("${{"), 1)

    def test_every_run_wakes_the_controller_when_it_ends(self):
        for name in AGENTS:
            with self.subTest(workflow=name):
                lock = workflow(f"{name}.lock.yml")["jobs"]
                continuation = lock["continuation"]
                self.assertEqual(continuation["if"], "always()")
                # It waits for every trusted job after the agent.
                after = (set(source(name)["jobs"]) - {"agent", "continuation"}) | {"safe_outputs"}
                self.assertEqual(set(continuation["needs"]), after)
                [mint] = mints(continuation["steps"])
                self.assertEqual(mint["with"]["owner"], CONTROL_OWNER)
                self.assertEqual({k: v for k, v in mint["with"].items() if k.startswith("permission-")},
                                 {"permission-contents": "read", "permission-actions": "write"})
                self.assertTrue(running(continuation["steps"], "gh workflow run controller.yml"))

    def test_reviewers_of_the_review_loop_cannot_write(self):
        overrides = json.loads(source("worker")["engine"]["config"])["settings"]["subagents"]["agentOverrides"]
        self.assertFalse({"bash", "edit", "write"} & set(overrides["reviewer"]["tools"]))

    def test_every_tool_the_agent_job_downloads_is_checked(self):
        for name in AGENTS:
            for script in run_scripts(source(name)["pre-agent-steps"]):
                if re.search(r"\bcurl\b|\bwget\b", script) and "releases/download" in script:
                    with self.subTest(workflow=name, script=script[:80]):
                        self.assertIn("sha256sum -c", script)


class TestPlannerJobs(unittest.TestCase):
    def test_the_completeness_gate_runs_before_the_plan_is_uploaded(self):
        lock = workflow("planner.lock.yml")
        steps = lock["jobs"]["safe_outputs"]["steps"]
        [gate] = [s for s in running(steps, "python -m scripts.plan_gate") if "--resolve-task" not in s["run"]]
        [process] = [s for s in steps if s.get("id") == "process_safe_outputs"]
        self.assertLess(steps.index(gate), steps.index(process))
        self.assertNotIn("detection", lock["jobs"])

    def test_the_plan_comment_is_posted_with_the_control_app(self):
        notify = source("planner")["jobs"]["notify"]
        self.assertNotIn("issues", notify["permissions"])
        [mint] = mints(notify["steps"])
        self.assertEqual((mint["with"]["owner"], mint["with"]["repositories"]),
                         (CONTROL_OWNER, CONTROL_REPOSITORY))
        self.assertEqual(mint["with"]["permission-issues"], "write")
        [publish] = running(notify["steps"], "python -m scripts.plan_comment")
        self.assertEqual(publish["env"]["GH_TOKEN"], token_of(mint))
        # A retried planning run publishes the comment of its verified plan too.
        self.assertIn("!cancelled()", notify["if"])
        self.assertIn("needs.record.result == 'success'", notify["if"])


class TestWorkerPushJob(unittest.TestCase):
    def steps(self) -> list[dict]:
        return workflow("worker.lock.yml")["jobs"]["push"]["steps"]

    def test_every_token_of_the_push_job_is_restricted_to_the_one_fork(self):
        steps = self.steps()
        found = mints(steps)
        self.assertTrue(found)
        for mint in found:
            with self.subTest(token=mint["id"]):
                self.assertEqual(mint["with"]["owner"], FORK_OWNER)
                self.assertRegex(mint["with"]["repositories"], r"^\$\{\{ steps\.[a-z-]+\.outputs\.[a-z_]+ \}\}$")
                self.assertIn("RISEPROJECT_UPSTREAMING_APP_CLIENT_ID", mint["with"]["client-id"])
                self.assertIn(FORK_KEY, mint["with"]["private-key"])
                self.assertIn("if", mint)
        self.assertNotIn("environment", source("worker")["jobs"]["push"])
        agent = json.dumps(workflow("worker.lock.yml")["jobs"]["agent"])
        for mint in found:
            self.assertNotIn(f"steps.{mint['id']}", agent)

    def test_the_feedback_response_token_reaches_its_one_step(self):
        steps = self.steps()
        [mint] = [m for m in mints(steps) if "permission-pull-requests" in m["with"]]
        self.assertEqual({k: v for k, v in mint["with"].items() if k.startswith("permission-")},
                         {"permission-pull-requests": "write"})
        users = [s for s in steps if f"steps.{mint['id']}.outputs.token" in json.dumps(s)]
        [respond] = users
        self.assertIs(respond["continue-on-error"], True)
        self.assertIn(f"steps.{mint['id']}.outcome == 'success'", respond["if"])

    def test_the_rewrite_is_checked_without_a_token_and_never_pushed(self):
        steps = self.steps()
        [result] = running(steps, "python -m scripts.submission check-rewrite")
        run = result["run"]
        check = run.index("python -m scripts.submission check")
        self.assertIn("unset GH_TOKEN", run[:check])
        [push_mint] = [m for m in mints(steps) if m["with"].get("permission-contents") == "write"]
        self.assertIn(f"steps.{result['id']}.outputs.push == 'true'", push_mint["if"])

    def test_the_review_loop_summary_is_posted_once_with_the_fork_token(self):
        [post] = running(self.steps(), "python -m scripts.review_loop comment")
        self.assertIs(post["continue-on-error"], True)
        self.assertEqual(set(post["env"]), {"UPSTREAMING_FORK_TOKEN"})

    def test_the_report_and_the_feedback_responses_are_uploaded(self):
        uploads = [s for s in using(self.steps(), "actions/upload-artifact")
                   if s["with"].get("name") == "porting-publication"]
        [upload] = uploads
        paths = upload["with"]["path"].split()
        for path in ("in/report.json", "in/feedback-responses.json"):
            self.assertIn(path, paths)


class TestWorkerRunBound(unittest.TestCase):
    """The worker's agent may run for close to the 360 minutes GitHub-hosted
    runners allow a job, and everything that assumes a worker run's length
    follows its bound."""

    def test_the_agent_step_and_its_job_fit_under_the_runner_cap(self):
        jobs = workflow("worker.lock.yml")["jobs"]
        job = int(jobs["agent"]["timeout-minutes"])
        [step] = [s for s in jobs["agent"]["steps"] if s.get("id") == "agentic_execution"]
        agent = int(step["timeout-minutes"])
        # AWF stops the agent before the step's own bound fires.
        awf = int(re.search(r'agentTimeout\\":(\d+)}', (WORKFLOWS / "worker.lock.yml").read_text()).group(1))
        self.assertLess(awf, agent)
        # Setup before the agent and the uploads after it take a few minutes.
        self.assertGreaterEqual(job - agent, 15)
        self.assertLessEqual(job, 360 - 10)
        # The prompt's own deadlines fall inside the bound.
        text = prompt("worker")
        finish = int(re.search(r"finish by (\d+) minutes", text).group(1))
        stopped = int(re.search(r"stopped (\d+) minutes after you start", text).group(1))
        self.assertEqual(stopped, awf)
        self.assertLessEqual(finish, awf - 30)

    def test_the_task_deadline_covers_a_run(self):
        job = int(workflow("worker.lock.yml")["jobs"]["agent"]["timeout-minutes"])
        self.assertGreaterEqual(decide.TASK_DEADLINE_HOURS * 60, job)

    def test_the_mcp_gateway_session_default_outlasts_the_agent_job(self):
        # gh-aw renders `engine.mcp.session-timeout` as a `sessionTimeout` key
        # the gateway's schema rejects, so the worker states none and relies
        # on the gateway's default (6h in gh-aw-mcpg v0.5.6).
        self.assertNotIn("mcp", source("worker")["engine"])
        job = int(workflow("worker.lock.yml")["jobs"]["agent"]["timeout-minutes"])
        self.assertGreater(6 * 60, job)

    def test_every_lock_renders_only_gateway_config_keys_the_schema_allows(self):
        raw = (ROOT / "tests/fixtures/mcp-gateway-config.schema.json").read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(),
                         "448918b857f27064f884639beb929abfd4bac0dac44ed5fd602c5bcb4e64c7c4")
        validator = jsonschema.Draft202012Validator(json.loads(raw))
        locks = sorted(WORKFLOWS.glob("*.lock.yml"))
        self.assertTrue(locks)
        for lock in locks:
            config = gateway_config(lock.read_text())
            with self.subTest(lock=lock.name):
                allowed = validator.schema["definitions"]["gatewayConfig"]["properties"]
                self.assertLessEqual(set(config["gateway"]), set(allowed))
                self.assertLessEqual(set(config), set(validator.schema["properties"]))
                # The servers, which this test does not own, are left out;
                # `payloadDir` is a path the runner supplies at run time.
                gateway = {**config["gateway"], "payloadDir": "/tmp/payloads"}
                errors = [e.message for e in validator.iter_errors(
                    {**config, "mcpServers": {}, "gateway": gateway})]
                self.assertEqual(errors, [])

    def test_the_worker_is_told_the_report_size_limit(self):
        """The cap the prompt and the schema state is the one the gate and
        the artifact extraction apply."""
        limit = worker_report.MAX_REPORT_BYTES
        self.assertEqual(artifact.ALLOWED["report.json"], limit)
        schema = json.loads((ROOT / "schemas/worker_report.schema.json").read_text())
        for where, text in (("prompt", prompt("worker")), ("schema", schema["description"])):
            with self.subTest(where=where):
                self.assertIn(f"({limit} bytes)", text)


class TestIsolatedBuildDaemon(unittest.TestCase):
    """The planner and worker agents reach Docker only through the isolated
    build daemon: a rootless daemon in its own container, never the runner's."""

    SCRIPT = ROOT / "scripts/build_daemon.sh"

    def test_awf_attaches_the_gateway_and_the_daemon(self):
        for name in AGENTS:
            with self.subTest(workflow=name):
                args = source(name)["sandbox"]["agent"]["args"]
                attached = {args[i + 1] for i, a in enumerate(args[:-1]) if a == "--topology-attach"}
                self.assertEqual(attached, {"awmg-mcpg", "porting-buildd"})
                self.assertIn("DOCKER_HOST=unix:///tmp/gh-aw/buildd/docker.sock", args)
                # The client is the agent container's only: no step sets it.
                self.assertNotIn("DOCKER_HOST", str(source(name)["engine"]))
                execute = next(s for s in workflow(f"{name}.lock.yml")["jobs"]["agent"]["steps"]
                               if s.get("id") == "agentic_execution")["run"]
                # The CLI list replaces the generated one: it must still name
                # the gateway gh-aw generates.
                self.assertIn('\\"topologyAttach\\":[\\"awmg-mcpg\\"]', execute)
                self.assertIn('\\"isolation\\":true', execute)
                self.assertNotIn("--enable-dind", execute)

    def test_the_daemon_starts_after_the_checkout_and_stops_after_the_agent(self):
        for name in AGENTS:
            with self.subTest(workflow=name):
                src = source(name)
                steps = src["pre-agent-steps"]
                [daemon] = running(steps, "scripts/build_daemon.sh")
                [checkout] = running(steps, 'git remote add origin "https://github.com/$fork.git"')
                self.assertGreater(steps.index(daemon), steps.index(checkout))
                [stop] = running(src["post-steps"], "docker rm -f porting-buildd")
                self.assertEqual(stop["if"], "always()")
                # The stop runs after the agent: it runs nothing from the
                # workspace the agent could write.
                self.assertNotIn("scripts/", stop["run"])

    def test_the_daemon_is_unprivileged_and_confined(self):
        script = code(self.SCRIPT.read_text())
        self.assertRegex(script, r"daemon_image=\S+:[0-9.]+-dind-rootless@sha256:[0-9a-f]{64}\n")
        for forbidden in ("--privileged", "/var/run/docker.sock", "GITHUB_ENV", "GITHUB_PATH",
                          "--cap-add", "--network host", "--pid=", "--pid host"):
            self.assertNotIn(forbidden, script)
        self.assertIn('--user "$uid:$gid"', script)
        self.assertIn("docker network create --internal", script)
        # The pull daemon's runtime files never reach the agent's daemon.
        self.assertLess(script.index("docker rm -f porting-buildd-pull"),
                        script.index('rm -rf "$state/home/run"'))
        self.assertLess(script.index('rm -rf "$state/home/run"'), script.index('start "$name" "$park"'))


if __name__ == "__main__":
    unittest.main()
