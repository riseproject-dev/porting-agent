# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""A run that failed before its agent ran, for a step of the pipeline, is not
a failure of the task (worker run 45397386038 of sample-dev--widget/3 failed at
"Start MCP Gateway")."""

from __future__ import annotations

import copy
import io
import json
import re
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import yaml

from pipeline import collect, pipeline_failure
from pipeline import tick as tick_module

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "live-widget-gateway"
WORKFLOWS = ROOT / ".github" / "workflows"


def live():
    data = json.loads((FIXTURE / "worker-run-45397386038.json").read_text())
    return data["run"], data["jobs"]


REFUSED = {"items": [{
    "type": "report_incomplete", "reason": "infrastructure_error", "output_id": "so_1",
    "details": "All 1 Pi provider requests failed before safe outputs were emitted. Last "
               "provider failure: HTTP 400; message=\"credit balance is too low\"."}],
    "errors": []}


def output_zip(output) -> bytes:
    """The artifact of a run that holds ``output`` as its agent output."""
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        archive.writestr(pipeline_failure.OUTPUT_FILE, json.dumps(output))
        archive.writestr("agent_execution_exit_code.txt", "1")
    return data.getvalue()


def fail_step(jobs, job, step, conclusion="failure"):
    """``jobs`` with ``step`` of ``job`` concluded ``conclusion``, and every
    step after it skipped, as GitHub reports a failure."""
    jobs = copy.deepcopy(jobs)
    target = next(j for j in jobs if j["name"] == job)
    hit = False
    for s in target["steps"]:
        if hit and s["conclusion"] == "success" and s["number"] < 100 and \
                s["name"].startswith(("Mount", "Clean", "Audit", "Execute")):
            s["conclusion"] = "skipped"
        if s["name"] == step:
            s["conclusion"] = conclusion
            hit = True
    target["conclusion"] = "failure"
    return jobs


class TestClassify(unittest.TestCase):
    def test_the_gateway_failure_of_the_live_run_is_the_pipeline(self):
        run, jobs = live()
        self.assertEqual(pipeline_failure.classify(run, jobs),
                         {"pipeline": True, "job": "agent", "step": "Start MCP Gateway",
                          "head_sha": "db37ee679561919520f8d28ab28a849c192420d6",
                          "ended_at": "2026-11-24T12:54:51Z"})

    def test_a_failed_activation_is_the_pipeline(self):
        run, jobs = live()
        jobs = copy.deepcopy(jobs)
        for j in jobs:
            if j["name"] == "activation":
                j["conclusion"] = "failure"
                j["steps"] = [{"number": 1, "name": "Set up job", "status": "completed",
                               "conclusion": "success"},
                              {"number": 2, "name": "Validate the activation", "status": "completed",
                               "conclusion": "failure"}]
            elif j["name"] == "agent":
                j["conclusion"] = "skipped"
                j["steps"] = []
        self.assertEqual(pipeline_failure.classify(run, jobs)["job"], "activation")

    def test_a_failed_contribution_step_is_the_tasks(self):
        run, jobs = live()
        # The fork checkout failed, so the gateway was never started.
        failed = copy.deepcopy(jobs)
        agent = next(j for j in failed if j["name"] == "agent")
        for s in agent["steps"]:
            if s["name"] == "Start MCP Gateway":
                s["conclusion"] = "skipped"
            if s["name"] == "Check out the contribution fork at the expected head (read-only)":
                s["conclusion"] = "failure"
        self.assertIsNone(pipeline_failure.classify(run, failed))

    def test_a_failed_agent_step_is_the_tasks(self):
        run, jobs = live()
        failed = copy.deepcopy(jobs)
        agent = next(j for j in failed if j["name"] == "agent")
        for s in agent["steps"]:
            if s["name"] == "Start MCP Gateway":
                s["conclusion"] = "success"
            if s["name"] == "Execute Pi CLI":
                s["conclusion"] = "failure"
        self.assertIsNone(pipeline_failure.classify(run, failed))

    def test_a_cancelled_or_timed_out_run_is_not_a_failure(self):
        run, jobs = live()
        for conclusion in ("cancelled", "timed_out", "success", None):
            with self.subTest(conclusion=conclusion):
                self.assertIsNone(pipeline_failure.classify(dict(run, conclusion=conclusion), jobs))
        self.assertIsNone(pipeline_failure.classify(dict(run, status="in_progress"), jobs))

    def test_a_lost_runner_is_not_a_failure_of_a_step(self):
        run, jobs = live()
        lost = copy.deepcopy(jobs)
        agent = next(j for j in lost if j["name"] == "agent")
        for s in agent["steps"]:
            if s["conclusion"] == "failure":
                s["conclusion"] = "cancelled"
        self.assertIsNone(pipeline_failure.classify(run, lost))
        agent["steps"] = []
        self.assertIsNone(pipeline_failure.classify(run, lost))

    def test_a_step_before_the_agent_that_is_not_listed_is_the_pipelines(self):
        run, jobs = live()
        self.assertEqual(pipeline_failure.classify(
            run, fail_step(jobs, "agent", "Install pinned Pi and create credential-free unsandboxed "
                                          "engine wrapper"))["step"].split()[0], "Install")

    def test_each_workflow_has_its_own_contribution_steps(self):
        run, jobs = live()
        for workflow, step in (
                ("planner.lock.yml", "Check out the upstream project (read-only)"),
                ("worker.lock.yml", "Check out the contribution fork at the expected head "
                                    "(read-only)")):
            failed = copy.deepcopy(jobs)
            agent = next(j for j in failed if j["name"] == "agent")
            agent["steps"] = [{"number": 1, "name": step, "status": "completed",
                               "conclusion": "failure"},
                              {"number": 2, "name": "Execute Pi CLI", "status": "completed",
                               "conclusion": "skipped"}]
            with self.subTest(workflow=workflow):
                found = pipeline_failure.classify(
                    dict(run, path=f".github/workflows/{workflow}"), failed)
                self.assertIsNone(found)
        # Another workflow's contribution step fails the task, whichever
        # workflow it is read as: an unknown workflow keeps all of them.
        failed = copy.deepcopy(jobs)
        agent = next(j for j in failed if j["name"] == "agent")
        agent["steps"] = [{"number": 1, "name": "Check out the upstream project (read-only)",
                           "status": "completed", "conclusion": "failure"}]
        self.assertIsNone(pipeline_failure.classify(dict(run, path=".github/workflows/x.yml"),
                                                    failed))


class TestWorkflowContract(unittest.TestCase):
    def frontmatter(self, name):
        return yaml.safe_load((WORKFLOWS / name).read_text().split("---", 2)[1])

    def test_resolving_the_task_is_a_step_of_the_pipeline_not_of_the_contribution(self):
        """The task file, the plan, the history and the report are what the
        controller committed, read at a pinned commit and digest: a step that
        cannot read them is a failure of the pipeline, so it is not a
        contribution step."""
        run, jobs = live()
        for name in ("worker", "planner"):
            steps = self.frontmatter(f"{name}.md")["pre-agent-steps"]
            [resolve] = [s for s in steps if "-m scripts.task_file resolve" in s.get("run", "")]
            self.assertTrue(resolve["name"].startswith("Resolve the task and fetch the pinned"))
            self.assertNotIn(resolve["name"],
                             pipeline_failure.CONTRIBUTION_STEPS[f"{name}.lock.yml"])
            for step in steps:
                if "git checkout" in step.get("run", ""):
                    self.assertIn(step["name"],
                                  pipeline_failure.CONTRIBUTION_STEPS[f"{name}.lock.yml"])
            failed = copy.deepcopy(jobs)
            agent = next(j for j in failed if j["name"] == "agent")
            agent["steps"] = [{"number": 1, "name": resolve["name"], "status": "completed",
                               "conclusion": "failure"},
                              {"number": 2, "name": "Execute Pi CLI", "status": "completed",
                               "conclusion": "skipped"}]
            found = pipeline_failure.classify(
                dict(run, path=f".github/workflows/{name}.lock.yml"), failed)
            self.assertEqual(found["step"], resolve["name"])

    def test_the_agent_step_runs_once_in_each_lock(self):
        for name in pipeline_failure.CONTRIBUTION_STEPS:
            text = (WORKFLOWS / name).read_text()
            self.assertEqual(len(re.findall(rf"^\s+- name: {re.escape(pipeline_failure.AGENT_STEP)}$",
                                            text, re.M)), 1, name)

    def test_every_contribution_step_is_a_step_of_its_workflow(self):
        for name, steps in pipeline_failure.CONTRIBUTION_STEPS.items():
            lock = yaml.safe_load((WORKFLOWS / name).read_text())
            names = {s.get("name") for job in lock["jobs"].values() for s in job.get("steps", [])}
            self.assertLessEqual(steps, names, name)

    # The pre-agent and custom steps of the sources that do not depend on the
    # contribution: a failure in one of them is the pipeline's.
    PIPELINE_STEPS = frozenset({
        "Register pinned riscv64 QEMU binfmt", "Install pinned gh-act when available",
        # It starts the agents' Docker and pulls the one fixed image of the
        # pipeline, whatever the contribution.
        "Start the isolated build daemon", "Stop the isolated build daemon",
        # It relays the agent's SSH to one fixed address, whatever the contribution.
        "Start the jump forwarder", "Stop the jump forwarder",
        # They read what the controller committed, at a pinned commit and digest.
        "Resolve the task and fetch the pinned plan and history",
        "Resolve the task and fetch the pinned history",
        "Resolve the task and fetch the pinned plan, history and report",
        "Split Pi provider authentication from untrusted tool environment",
        "Configure foreground review children",
        "Suspend workflow commands around untrusted agent output",
        "Resume workflow commands after untrusted agent output",
        "Install ripgrep and fd for the agent's grep and find tools",
        "Make the home directories the sandbox mounts read-only to the agent",
        "Make the code that the steps after the agent run unwritable by the agent",
        "Seal the workspace's git checkout against the agent",
    })

    def test_every_pre_agent_and_custom_step_is_a_contribution_step_or_the_pipelines(self):
        # A step added to a source must be classified here, and a step that
        # reads the contribution listed in `CONTRIBUTION_STEPS`.
        for name in ("worker", "planner"):
            data = self.frontmatter(f"{name}.md")
            listed = pipeline_failure.CONTRIBUTION_STEPS[f"{name}.lock.yml"]
            for step in (s for key in ("pre-agent-steps", "steps", "post-steps")
                         for s in data.get(key, [])):
                title = step.get("name")
                if title is None:
                    continue     # an action step without a name (setup-uv)
                self.assertTrue(title in listed or title in self.PIPELINE_STEPS,
                                f"{name}.md: step {title!r} is in neither "
                                "CONTRIBUTION_STEPS nor PIPELINE_STEPS")
                self.assertFalse(title in listed and title in self.PIPELINE_STEPS, title)


class TestVersion(unittest.TestCase):
    def test_the_version_of_a_checkout_is_the_version_of_its_api_tree(self):
        with tempfile.TemporaryDirectory() as root:
            repo = Path(root)
            env = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            (repo / "a.py").write_text("a")
            (repo / "scripts").mkdir()
            (repo / "scripts" / "b.sh").write_text("b")
            (repo / ".state").mkdir()
            (repo / ".state" / "x.json").write_text("{}")
            subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(repo), *env, "commit", "-qm", "one"], check=True)
            first = tick_module.pipeline_version(repo)
            sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True,
                                 capture_output=True, text=True).stdout.strip()
            listing = subprocess.run(["git", "-C", str(repo), "ls-tree", "HEAD"], check=True,
                                     capture_output=True, text=True).stdout.splitlines()
            entries = []
            for line in listing:
                meta, _, path = line.partition("\t")
                mode, kind, object_id = meta.split()
                entries.append({"mode": mode, "type": kind, "sha": object_id, "path": path})
            api = mock.Mock()
            api.get.return_value = {"tree": entries, "truncated": False}
            collect._TREE_VERSIONS.clear()
            self.assertEqual(collect.pipeline_version_at(api, sha), first)
            collect.pipeline_version_at(api, sha)
            self.assertEqual(api.get.call_count, 1)        # cached per commit
            # A state commit does not change the version.
            (repo / ".state" / "y.json").write_text("{}")
            subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(repo), *env, "commit", "-qm", "two"], check=True)
            self.assertEqual(tick_module.pipeline_version(repo), first)
            (repo / "a.py").write_text("changed")
            subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(repo), *env, "commit", "-qm", "three"], check=True)
            self.assertNotEqual(tick_module.pipeline_version(repo), first)
        self.assertIsNone(pipeline_failure.tree_version([]))
        self.assertIsNone(pipeline_failure.tree_version(["040000 tree abc\t.state"]))

    def test_the_version_of_a_real_main_commit_is_read_alike_from_git_and_the_api(self):
        data = json.loads((FIXTURE / "main-tree.json").read_text())
        api = mock.Mock()
        api.get.return_value = data["api"]
        collect._TREE_VERSIONS.clear()
        from_api = collect.pipeline_version_at(api, data["commit"])
        listing = subprocess.CompletedProcess([], 0, stdout=data["ls_tree"])
        with mock.patch("subprocess.run", return_value=listing):
            from_git = tick_module.pipeline_version(Path("."))
        self.assertIsNotNone(from_git)
        self.assertEqual(from_api, from_git)
        # `.state` is no part of it.
        self.assertTrue(any(e["path"] == ".state" for e in data["api"]["tree"]))
        without = dict(data["api"], tree=[e for e in data["api"]["tree"] if e["path"] != ".state"])
        api.get.return_value = without
        collect._TREE_VERSIONS.clear()
        self.assertEqual(collect.pipeline_version_at(api, data["commit"]), from_api)

    def test_a_truncated_or_malformed_tree_is_no_version(self):
        api = mock.Mock()
        collect._TREE_VERSIONS.clear()
        for body in ({"tree": [], "truncated": True}, {"tree": "x"}, None):
            api.get.return_value = body
            with self.assertRaises(collect.CollectError):
                collect.pipeline_version_at(api, "a" * 40)
        with self.assertRaises(collect.CollectError):
            collect.pipeline_version_at(api, "not a commit")


def agent_failed():
    """The live run with its agent step as the only failed step."""
    run, jobs = live()
    jobs = copy.deepcopy(jobs)
    for step in next(j for j in jobs if j["name"] == "agent")["steps"]:
        if step["name"] == pipeline_failure.AGENT_STEP:
            step["conclusion"] = "failure"
        elif step["conclusion"] == "failure":
            step["conclusion"] = "success"
    return run, jobs


def agent_ended():
    """The live run with every step of its agent job passed: the agent ended
    by itself and the run failed later."""
    run, jobs = live()
    jobs = copy.deepcopy(jobs)
    agent = next(j for j in jobs if j["name"] == "agent")
    agent["conclusion"] = "success"
    for step in agent["steps"]:
        step["conclusion"] = "success"
    return run, jobs


NO_RESULT = {"items": [{
    "type": "report_incomplete", "reason": "missing_terminal_safe_output",
    "details": "Failure classification: missing_terminal_safe_output"}], "errors": []}
CREDIT = '400 {"type":"error","error":{"type":"invalid_request_error","message":"Your credit ' \
         'balance is too low to access the API."},"request_id":"req_1"}'


def session_error(text):
    return {"type": "session.error", "message": {"role": "assistant", "content": []},
            "data": {"error": text, "model": "m"}}


# A session that ran a tool, was refused a request and was closed by the harness.
CUT = [{"type": "session.start"}, {"type": "tool.execution_complete", "data": {"error": CREDIT}},
       session_error(CREDIT), {"type": "session.idle", "aborted": False},
       {"type": "session.result", "data": {"numTurns": 17, "errors": [CREDIT]}},
       {"type": "agent.execution", "data": {"exitCode": 0}}]


def session_zip(events) -> bytes:
    """The artifact of a run that holds ``events`` as its session log."""
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        archive.writestr(pipeline_failure.SESSION_FILE,
                         "".join(json.dumps(e) + "\n" for e in events))
        archive.writestr("sandbox/agent/logs/" + pipeline_failure.SESSION_FILE, "{}\n")
    return data.getvalue()


class TestRunRead(unittest.TestCase):
    def test_the_live_run_is_read_from_its_run_and_its_jobs(self):
        run, jobs = live()
        api = mock.Mock()
        api.get.return_value = run
        api.paginate.return_value = jobs
        found = collect.agent_run_failure(api, "45397386038")
        self.assertEqual(found["step"], "Start MCP Gateway")
        self.assertIn("/runs/45397386038/attempts/1/jobs", api.paginate.call_args.args[0])

    def test_a_run_that_did_not_fail_or_is_gone_is_not_a_failure(self):
        api = mock.Mock()
        # Cancelled after its jobs ran: the task's own, so no failure.
        run, jobs = live()
        api.paginate.return_value = jobs
        api.get.return_value = dict(run, conclusion="cancelled")
        self.assertIsNone(collect.agent_run_failure(api, "1"))
        # A run that succeeded is not read for its jobs.
        api.paginate.reset_mock()
        api.get.return_value = dict(run, conclusion="success")
        self.assertIsNone(collect.agent_run_failure(api, "1"))
        api.paginate.assert_not_called()
        api.get.side_effect = collect.CollectError("gone", status=404)
        self.assertIsNone(collect.agent_run_failure(api, "1"))
        api.get.side_effect = collect.CollectError("down", status=502)
        with self.assertRaises(collect.CollectError):
            collect.agent_run_failure(api, "1")
        with self.assertRaises(collect.CollectError):
            collect.agent_run_failure(api, "12; rm")

    def test_a_run_the_model_provider_refused_is_the_pipelines(self):
        """The agent step failed and the harness reported, as the only item
        of the agent output, that no provider request was answered: the
        output is read from the artifact of the run."""
        run, jobs = agent_failed()
        api = mock.Mock()
        api.get.return_value = run
        api.paginate.side_effect = lambda path, **_: (
            [{"id": 9, "name": pipeline_failure.OUTPUT_ARTIFACT, "expired": False},
             {"id": 8, "name": "agent", "expired": False}] if "/artifacts" in path else jobs)
        api.get_bytes.return_value = output_zip(REFUSED)
        found = collect.agent_run_failure(api, "45397386038")
        self.assertEqual(found, {"pipeline": True, "job": "agent",
                                 "step": pipeline_failure.PROVIDER_STEP,
                                 "head_sha": run["head_sha"], "ended_at": run["updated_at"]})
        self.assertIn("/actions/artifacts/9/zip", api.get_bytes.call_args.args[0])
        # Any other output is the agent's own, and so is a run without one.
        for output in ({"items": []}, {"items": REFUSED["items"] * 2},
                       {"items": [dict(REFUSED["items"][0], reason="other")]},
                       {"items": [dict(REFUSED["items"][0], details="I could not finish.")]},
                       {"items": [dict(REFUSED["items"][0], type="noop")]}, [], "x"):
            api.get_bytes.return_value = output_zip(output)
            self.assertIsNone(collect.agent_run_failure(api, "45397386038"), output)
        api.get_bytes.return_value = b"not a zip"
        self.assertIsNone(collect.agent_run_failure(api, "45397386038"))
        api.paginate.side_effect = lambda path, **_: [] if "/artifacts" in path else jobs
        self.assertIsNone(collect.agent_run_failure(api, "45397386038"))
        # A failed read of the artifact decides nothing this tick.
        api.paginate.side_effect = lambda path, **_: (
            [{"id": 9, "name": pipeline_failure.OUTPUT_ARTIFACT}] if "/artifacts" in path else jobs)
        api.get_bytes.side_effect = collect.CollectError("down", status=502)
        with self.assertRaises(collect.CollectError):
            collect.agent_run_failure(api, "45397386038")

    def test_a_session_the_provider_ended_is_the_pipelines(self):
        """The agent ran turns, the provider refused a request and the run
        ended without a Result: the refusal is the last event of the agent
        in the session log of the run, read from its artifact."""
        run, jobs = agent_ended()
        api = mock.Mock()
        api.get.return_value = run
        listed = [{"id": 9, "name": pipeline_failure.OUTPUT_ARTIFACT, "expired": False},
                  {"id": 8, "name": "agent", "expired": False, "size_in_bytes": 4096}]
        api.paginate.side_effect = lambda path, **_: listed if "/artifacts" in path else jobs
        zips = {"9": output_zip(NO_RESULT), "8": session_zip(CUT)}
        api.get_bytes.side_effect = lambda path, **_: zips[path.split("/")[-2]]
        found = collect.agent_run_failure(api, "45397386038")
        self.assertEqual(found, {"pipeline": True, "job": "agent",
                                 "step": pipeline_failure.PROVIDER_CUT_STEP,
                                 "head_sha": run["head_sha"], "ended_at": run["updated_at"]})
        # A streamed refusal carries no HTTP status before its envelope.
        zips["8"] = session_zip(CUT[:-4] + [session_error(CREDIT[4:])] + CUT[-3:])
        self.assertIsNotNone(collect.agent_run_failure(api, "45397386038"))
        # The same holds for a run whose agent step failed after its turns.
        failed = agent_failed()[1]
        api.paginate.side_effect = lambda path, **_: listed if "/artifacts" in path else failed
        zips["8"] = session_zip(CUT)
        self.assertEqual(collect.agent_run_failure(api, "45397386038")["step"],
                         pipeline_failure.PROVIDER_CUT_STEP)
        api.paginate.side_effect = lambda path, **_: listed if "/artifacts" in path else jobs
        # A session that went on after an error, one that ended on an event
        # of the agent, an error about the request, and an unreadable log
        # are the task's.
        went_on = CUT[:-3] + [{"type": "assistant.message", "data": {}}] + CUT[-3:]
        about_request = '400 {"type":"error","error":{"type":"invalid_request_error",' \
                        '"message":"prompt is too long"}}'
        for events in (went_on, CUT[:-4] + CUT[-3:],
                       CUT[:-4] + [session_error(about_request)] + CUT[-3:],
                       CUT[:-4] + [session_error("the stream ended")] + CUT[-3:], []):
            zips["8"] = session_zip(events)
            self.assertIsNone(collect.agent_run_failure(api, "45397386038"), events)
        zips["8"] = b"not a zip"
        self.assertIsNone(collect.agent_run_failure(api, "45397386038"))
        # An overloaded provider is the provider's.
        zips["8"] = session_zip(CUT[:-4] + [session_error(
            '529 {"type":"error","error":{"type":"overloaded_error","message":"Overloaded"}}')]
            + CUT[-3:])
        self.assertIsNotNone(collect.agent_run_failure(api, "45397386038"))
        # An agent that emitted anything, or reported for itself, is the task's.
        zips["8"] = session_zip(CUT)
        for output in ({"items": []}, REFUSED,
                       {"items": NO_RESULT["items"] + [{"type": "noop"}]}):
            zips["9"] = output_zip(output)
            self.assertIsNone(collect.agent_run_failure(api, "45397386038"), output)
        zips["9"] = output_zip(NO_RESULT)
        # A session artifact that is absent, too large or of an unknown size
        # is not read.
        calls = api.get_bytes.call_count
        for agent in ([], [dict(listed[1], expired=True)],
                      [{"id": 8, "name": "agent"}],
                      [dict(listed[1], size_in_bytes=pipeline_failure.MAX_SESSION_ARTIFACT_BYTES + 1)]):
            both = [listed[0]] + agent
            api.paginate.side_effect = lambda path, both=both, **_: (
                both if "/artifacts" in path else jobs)
            self.assertIsNone(collect.agent_run_failure(api, "45397386038"), agent)
        self.assertEqual(api.get_bytes.call_count, calls + 4)
        # A failed read of the session decides nothing this tick.
        api.paginate.side_effect = lambda path, **_: listed if "/artifacts" in path else jobs

        def down(path, **_):
            if path.split("/")[-2] == "8":
                raise collect.CollectError("down", status=502)
            return zips["9"]
        api.get_bytes.side_effect = down
        with self.assertRaises(collect.CollectError):
            collect.agent_run_failure(api, "45397386038")

    def test_a_provider_failure_is_read_while_github_lists_no_steps(self):
        """For a while after a run ends, GitHub can list its jobs with no
        steps: the agent output and the session log still say that the
        provider refused the agent, and a run without that evidence stays
        the task's."""
        run, jobs = agent_failed()
        # As GitHub returned them: a runner, and no steps.
        unlisted = [dict(j, steps=[], runner_name="GitHub Actions 1") for j in jobs]
        api = mock.Mock()
        api.get.return_value = run
        listed = [{"id": 9, "name": pipeline_failure.OUTPUT_ARTIFACT, "expired": False},
                  {"id": 8, "name": "agent", "expired": False, "size_in_bytes": 4096}]
        api.paginate.side_effect = lambda path, **_: listed if "/artifacts" in path else unlisted
        zips = {"9": output_zip(REFUSED), "8": session_zip([])}
        api.get_bytes.side_effect = lambda path, **_: zips[path.split("/")[-2]]
        self.assertEqual(collect.agent_run_failure(api, "47243999567")["step"],
                         pipeline_failure.PROVIDER_STEP)
        zips.update({"9": output_zip(NO_RESULT), "8": session_zip(CUT)})
        self.assertEqual(collect.agent_run_failure(api, "47243999567")["step"],
                         pipeline_failure.PROVIDER_CUT_STEP)
        # The same with an agent job that GitHub reports passed.
        passed = [dict(j, conclusion="success") if j["name"] == "agent" else j for j in unlisted]
        api.paginate.side_effect = lambda path, **_: listed if "/artifacts" in path else passed
        self.assertIsNotNone(collect.agent_run_failure(api, "47243999567"))
        api.paginate.side_effect = lambda path, **_: listed if "/artifacts" in path else unlisted
        # Without the evidence of the provider, the run is the task's.
        zips.update({"9": output_zip({"items": []}), "8": session_zip(CUT)})
        self.assertIsNone(collect.agent_run_failure(api, "47243999567"))
        zips.update({"9": output_zip(NO_RESULT), "8": session_zip([])})
        self.assertIsNone(collect.agent_run_failure(api, "47243999567"))
        # An agent job that did not end is not read as unlisted.
        skipped = [dict(j, conclusion="skipped") if j["name"] == "agent" else j for j in unlisted]
        self.assertFalse(pipeline_failure.agent_steps_unlisted(run, skipped))
        self.assertFalse(pipeline_failure.agent_steps_unlisted(dict(run, conclusion="cancelled"),
                                                               unlisted))
        self.assertFalse(pipeline_failure.agent_steps_unlisted(run, jobs))

    def test_a_run_whose_agent_did_not_run_is_not_read_for_its_session(self):
        run, jobs = agent_ended()
        api = mock.Mock()
        api.get.return_value = dict(run, conclusion="cancelled")
        api.paginate.return_value = jobs
        self.assertIsNone(collect.agent_run_failure(api, "45397386038"))
        api.get_bytes.assert_not_called()

    def test_a_held_session_the_provider_ended_names_it(self):
        reading = {"pipeline": True, "run_id": "7", "job": "agent", "version": "v1",
                   "step": pipeline_failure.PROVIDER_CUT_STEP,
                   "ended_at": "2026-11-24T13:00:00+00:00", "count": 1}
        now = tick_module._utc("2026-11-24T13:05:00+00:00")
        gate = tick_module._pipeline_gate(reading, {}, "v1", False, now)
        self.assertIn("held: task run 7 ended without a Result when the model provider "
                      "refused a request", gate["entry"]["decision"])

    def test_the_output_is_not_read_for_a_run_that_failed_elsewhere(self):
        run, jobs = live()
        api = mock.Mock()
        api.get.return_value = run
        api.paginate.return_value = fail_step(
            jobs, "agent", "Check out the contribution fork at the expected head (read-only)")
        self.assertIsNone(collect.agent_run_failure(api, "45397386038"))
        api.get_bytes.assert_not_called()

    def test_a_held_provider_failure_names_the_provider(self):
        reading = {"pipeline": True, "run_id": "7", "job": "agent", "version": "v1",
                   "step": pipeline_failure.PROVIDER_STEP,
                   "ended_at": "2026-11-24T13:00:00+00:00", "count": 1}
        now = tick_module._utc("2026-11-24T13:05:00+00:00")
        gate = tick_module._pipeline_gate(reading, {}, "v1", False, now)
        self.assertIn("held: task run 7 failed with no request answered by the model provider",
                      gate["entry"]["decision"])
        self.assertIn("free relaunch 1 of 3", gate["entry"]["decision"])

    def test_the_readings_of_a_tick(self):
        """The completed run of a launched task is read: its Result and, when
        it failed, whether it failed before its agent for the pipeline."""
        record = json.loads((FIXTURE / "contribution.json").read_text())
        key = record["active_task"]["dedupe_key"]
        record["active_task"]["launched_at"] = record["active_task"]["requested_at"]
        runs = [{"id": "7", "name": key, "status": "completed", "conclusion": "failure",
                 "created_at": "2026-11-24T12:00:00Z"}]
        result = {"run_id": "7", "status": "completed", "conclusion": "failure",
                  "ended_at": "2026-11-24T13:00:00Z", "publication": False}
        failure = {"pipeline": True, "job": "agent", "step": "Start MCP Gateway",
                   "head_sha": "d" * 40, "ended_at": "2026-11-24T13:00:00Z"}
        with mock.patch.object(collect, "worker_run_result", return_value=dict(result)), \
                mock.patch.object(collect, "agent_run_failure", return_value=failure), \
                mock.patch.object(collect, "pipeline_version_at", return_value="v1"):
            got = tick_module.task_run_readings(None, {"c": record}, runs)
        self.assertEqual(got[key]["result"], result)
        self.assertEqual(got[key]["failure"], {
            "run_id": "7", "pipeline": True, "job": "agent", "step": "Start MCP Gateway",
            "version": "v1", "count": 1, "ended_at": "2026-11-24T13:00:00Z"})
        # A run that has not completed, or of a task not launched, is not
        # read; a failed read leaves no reading.
        for changed in ({"status": "in_progress"}, {"name": "other"}):
            self.assertEqual(tick_module.task_run_readings(
                None, {"c": record}, [dict(runs[0], **changed)]), {})
        with mock.patch.object(collect, "worker_run_result",
                               side_effect=collect.CollectError("boom")):
            self.assertEqual(tick_module.task_run_readings(None, {"c": record}, runs), {})
        unlaunched = dict(record, active_task=dict(record["active_task"], launched_at=None))
        self.assertEqual(tick_module.task_run_readings(None, {"c": unlaunched}, runs), {})


if __name__ == "__main__":
    unittest.main()
