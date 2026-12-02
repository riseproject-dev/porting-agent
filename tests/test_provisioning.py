# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Fork provisioning is a plain library the controller's pass calls: scoped,
never a reset, and every way it ends is an outcome the controller folds."""
import ast
import base64
import copy
import json
import unittest
import unittest.mock
import urllib.error
from datetime import datetime
from pathlib import Path

import capacity
import collect
import commands
import controller
import engine
import lifecycle
import provisioning
import reconcile
import schemas
from tests.helpers import (
    NOW,
    SHA_A,
    SHA_B,
    SHA_C,
    apply_command,
    contribution,
    holding_task,
    policy,
    steering_list,
)

FORK = "riseproject-upstreaming/proj"
UP = "example/proj"
OPEN = policy(read_only=False)


def request(**over):
    """A bound request in `queued.provisioning`, which names no fork yet."""
    rec = contribution(phase="queued", activity="provisioning", fork=None)
    rec.update(over)
    return rec


def recorded(**fork):
    """A request that returned to `queued.provisioning` with its fork."""
    rec = contribution(phase="queued", activity="provisioning")
    rec["fork"] = dict(rec["fork"], **fork)
    return rec


class Api:
    def __init__(self, exists=True, head=None):
        self.exists, self.head = exists, head
        self.writes = []
        self.parent = 1
        self.defaults = {"default_workflow_permissions": "read", "can_approve_pull_request_reviews": False}
        self.actions = {"enabled": True, "allowed_actions": "all"}
        self.workflows_registered = False
        self.deny_settings = False
        # How many reads of the fork still answer 404 after its creation.
        self.pending_reads = 0
        self.source = {"id": 1, "full_name": UP, "default_branch": "main"}
        self.fail_reads = False

    def fork(self):
        return {"id": 2, "full_name": FORK, "fork": True, "archived": False, "default_branch": "main",
                "parent": {"id": self.parent, "full_name": UP}}

    def get(self, path):
        if self.fail_reads:
            raise collect.CollectError(f"GET {path}: HTTP 502")
        if path == f"/repos/{UP}":
            return dict(self.source)
        if path == f"/repos/{UP}/git/commits/{SHA_C}":
            return {"sha": SHA_C}
        if path == f"/repos/{FORK}":
            if not self.exists:
                raise collect.CollectError("HTTP 404")
            if self.pending_reads:
                self.pending_reads -= 1
                raise collect.CollectError("HTTP 404")
            return self.fork()
        if path == f"/repos/{FORK}/branches/riscv64-dev":
            if self.head is None:
                raise collect.CollectError("HTTP 404")
            return {"name": "riscv64-dev", "commit": {"sha": self.head, "commit": {"tree": {"sha": "d" * 40}}, "parents": []}}
        if path == f"/repos/{FORK}/actions/permissions/workflow":
            return self.defaults
        if path == f"/repos/{FORK}/actions/permissions":
            return self.actions
        if path == f"/repos/{FORK}/actions/workflows?per_page=100":
            workflows = ([{"path": ".github/workflows/wheels.yml", "state": "disabled_manually"},
                          {"path": ".github/workflows/publish.yml", "state": "active"}]
                         if self.workflows_registered else [])
            return {"total_count": len(workflows), "workflows": workflows}
        if path == f"/repos/{FORK}/contents/.github/workflows?ref=main":
            return [{"type": "file", "name": "wheels.yml", "path": ".github/workflows/wheels.yml"},
                    {"type": "file", "name": "publish.yml", "path": ".github/workflows/publish.yml"}]
        if path.startswith(f"/repos/{FORK}/contents/"):
            text = "name: Wheel tests\npermissions: {contents: read}\njobs: {}\n"
            if "publish.yml" in path:
                text = ("on: push\npermissions: {contents: write}\n"
                        "jobs: {release: {runs-on: ubuntu-latest, steps: []}}\n")
            return {"type": "file", "encoding": "base64", "content": base64.b64encode(text.encode()).decode()}
        raise AssertionError(path)

    def paginate(self, path, **_kwargs):
        # The steering lists read for the task the controller allocates.
        found = steering_list(path)
        if found is None:
            raise AssertionError(path)
        return found

    def write(self, method, path, body):
        self.writes.append((method, path, copy.deepcopy(body)))
        if self.deny_settings and "/actions/permissions" in path:
            raise provisioning.ProvisionError("HTTP 403")
        if path == f"/repos/{UP}/forks":
            self.exists = True
            return self.fork()
        if path == f"/repos/{FORK}/git/refs":
            self.head = body["sha"]
        if path == f"/repos/{FORK}/actions/permissions/workflow":
            self.defaults = dict(body)
        if path == f"/repos/{FORK}/actions/permissions":
            was_enabled = self.actions.get("enabled")
            self.actions = dict(body)
            if was_enabled is False and body.get("enabled") is True:
                self.workflows_registered = True
        return {}


class TestProvisioning(unittest.TestCase):
    def test_a_publisher_runs_only_when_gated_away_from_the_pipeline_events(self):
        workflow = {True: {"pull_request": None}, "permissions": {"contents": "read"},
                    "jobs": {"build": {"steps": []},
                             "publish": {"permissions": {"id-token": "write"},
                                         "steps": [{"uses": "pypa/gh-action-pypi-publish@v1"},
                                                   {"run": "twine upload dist/*"}]}}}
        # OIDC is a write: on a pull request it may publish.
        self.assertTrue(provisioning._workflow_unsafe(workflow, "jobs: {}"))
        workflow["jobs"]["publish"]["if"] = "startsWith(github.ref, 'refs/tags/')"
        self.assertFalse(provisioning._workflow_unsafe(workflow, "jobs: {}"))
        workflow["jobs"]["publish"]["permissions"] = {"contents": "write"}
        self.assertFalse(provisioning._workflow_unsafe(workflow, "jobs: {}"))
        del workflow["jobs"]["publish"]["if"]
        self.assertTrue(provisioning._workflow_unsafe(workflow, "jobs: {}"))

    def test_create_and_exact_base_without_project_execution(self):
        rec = request()
        api = Api(exists=False)
        plan = provisioning.preflight(api, rec, OPEN)
        self.assertEqual(plan, {"contribution_id": rec["contribution_id"], "revision": rec["revision"],
                                "upstream": UP, "upstream_id": 1, "network_id": 1, "fork": FORK,
                                "fork_name": "proj", "fork_id": None, "recorded": False,
                                "base_sha": SHA_C, "create": True})
        plan = provisioning.create_or_reuse(api, api, plan, sleep=self.fail)
        self.assertEqual((plan["created"], plan["fork_id"]), (True, 2))
        outcome = provisioning.initialize(api, plan)
        self.assertEqual((outcome["status"], outcome["head_sha"], outcome["actions_read_only"]), ("provisioned", SHA_C, True))
        self.assertIn(("POST", f"/repos/{UP}/forks", {"organization": "riseproject-upstreaming", "name": "proj", "default_branch_only": True}), api.writes)
        self.assertIn(("POST", f"/repos/{FORK}/git/refs", {"ref": "refs/heads/riscv64-dev", "sha": SHA_C}), api.writes)
        self.assertIn(".github/workflows/publish.yml", outcome["disabled_workflows"])
        self.assertIn(".github/workflows/wheels.yml", outcome["enabled_workflows"])
        self.assertFalse(any(path == f"/repos/{FORK}/actions/permissions/workflow"
                             for _, path, _ in api.writes))
        toggles = [body["enabled"] for method, path, body in api.writes
                   if path == f"/repos/{FORK}/actions/permissions"]
        self.assertEqual(toggles, [False, True])

    def test_existing_fork_is_adopted_not_claimed_as_created(self):
        rec = request()
        api = Api(head=SHA_C)
        plan = provisioning.preflight(api, rec, OPEN)
        self.assertEqual((plan["create"], plan["fork_id"], plan["recorded"]), (False, 2, False))
        plan = provisioning.create_or_reuse(api, None, plan)
        self.assertFalse(plan["created"])
        done = provisioning.initialize(api, plan)
        self.assertEqual(done["head_sha"], SHA_C)
        self.assertFalse(any(p.endswith("/forks") or p.endswith("/git/refs") for _, p, _ in api.writes))

    def test_collision_is_rejected_before_any_write(self):
        rec = request()
        api = Api(head=SHA_B)
        plan = provisioning.preflight(api, rec, OPEN)
        with self.assertRaises(provisioning.ProvisionError) as raised:
            provisioning.initialize(api, plan)
        self.assertEqual(raised.exception.failure, "branch_conflict")
        self.assertEqual((api.writes, api.head), ([], SHA_B))
        api.parent = 99
        with self.assertRaises(provisioning.ProvisionError) as raised:
            provisioning.preflight(api, rec, OPEN)
        self.assertEqual((raised.exception.failure, raised.exception.clash["case"]),
                         ("fork_mismatch", "other_network"))
        # The fork is read again before it is set up.
        with self.assertRaises(provisioning.ProvisionError) as raised:
            provisioning.initialize(api, plan)
        self.assertEqual(raised.exception.failure, "fork_mismatch")
        self.assertEqual(api.writes, [])

    def test_permissions_or_missing_scope_never_use_a_fallback(self):
        rec = request()
        api = Api()
        plan = provisioning.preflight(api, rec, OPEN)
        api.defaults["default_workflow_permissions"] = "write"
        api.deny_settings = True
        with self.assertRaises(provisioning.ProvisionError):
            provisioning.initialize(api, plan)
        self.assertIsNone(api.head)
        with self.assertRaises(provisioning.ProvisionError):
            provisioning.WriteApi("")
        with self.assertRaises(provisioning.ProvisionError):
            provisioning.WriteApi(None)
        writer = provisioning.WriteApi("t")
        for method, path in (("DELETE", f"/repos/{FORK}"), ("PATCH", f"/repos/{FORK}"),
                             ("POST", "/user/repos"), ("PUT", f"/repos/{FORK}/../x")):
            with self.subTest(method=method, path=path), \
                    self.assertRaises(provisioning.ProvisionError):
                writer.write(method, path, {})

    def test_a_request_that_is_not_due_is_refused_before_any_read(self):
        rec = request()
        unbound = request()
        unbound["upstream"] = dict(unbound["upstream"], base_sha=None)
        cases = (
            (rec, policy(read_only=True), "the policy is read-only"),
            (rec, {}, "the policy is read-only"),
            (dict(rec, paused=True), OPEN, "the contribution is paused"),
            (dict(rec, activity="idle"), OPEN, "the contribution is not in queued.provisioning"),
            (dict(rec, phase="planning", activity="idle"), OPEN,
             "the contribution is not in queued.provisioning"),
            (dict(rec, active_operation_id="op-" + "1" * 24), OPEN, "an operation is open"),
            (unbound, OPEN, "the upstream is not bound"),
        )
        for changed, policy_, why in cases:
            with self.subTest(why=why):
                self.assertEqual(provisioning.refusal(changed, policy_), why)
                api = Api()
                api.get = self.fail
                with self.assertRaises(provisioning.ProvisionRefused) as raised:
                    provisioning.preflight(api, changed, policy_)
                self.assertEqual(str(raised.exception), why)
        self.assertIsNone(provisioning.refusal(rec, OPEN))

    def test_one_request_a_pass_the_least_failed_then_the_oldest(self):
        def due(cid, failures=0, created="2026-01-02T00:00:00+00:00", **over):
            rec = request(contribution_id=cid, created_at=created, **over)
            rec["budget"] = dict(rec["budget"], fork_provisioning=failures)
            return rec

        old, new = due("b--b/2", created="2026-01-01T00:00:00+00:00"), due("a--a/1")
        failing = due("c--c/3", failures=2, created="2025-01-01T00:00:00+00:00")
        self.assertEqual(provisioning.select([new, failing, old], OPEN), old)
        self.assertEqual(provisioning.select([failing, new], OPEN), new)
        self.assertEqual(provisioning.select([due("b--b/2"), due("a--a/1")], OPEN)["contribution_id"],
                         "a--a/1")
        # A request that is not due is never selected.
        self.assertEqual(provisioning.select([dict(old, paused=True), failing], OPEN), failing)
        self.assertIsNone(provisioning.select([dict(old, paused=True),
                                               contribution(phase="queued", activity="idle",
                                                            fork=None)], OPEN))
        self.assertIsNone(provisioning.select([old], policy(read_only=True)))
        self.assertIsNone(provisioning.select([], OPEN))
        # A record with no counter yet counts as never failed.
        fresh = request(contribution_id="d--d/4", created_at="2024-01-01T00:00:00+00:00")
        fresh["budget"].pop("fork_provisioning", None)
        self.assertEqual(provisioning.select([failing, fresh], OPEN), fresh)

    def test_preflight_binds_the_upstream_and_its_network(self):
        rec = request()
        api = Api(exists=False)
        api.source["source"] = {"id": 5, "full_name": "root/proj"}
        self.assertEqual(provisioning.preflight(api, rec, OPEN)["network_id"], 5)
        for name, source in (("id", {"id": 9, "full_name": UP}),
                             ("name", {"id": 1, "full_name": "example/renamed"})):
            with self.subTest(changed=name):
                api = Api()
                api.source = source
                with self.assertRaises(provisioning.ProvisionError) as raised:
                    provisioning.preflight(api, rec, OPEN)
                self.assertEqual(raised.exception.failure, "source_changed")
                self.assertNotIsInstance(raised.exception, provisioning.ProvisionRefused)
        moved = request()
        moved["upstream"] = dict(moved["upstream"], base_sha=SHA_A)

        class Rewritten(Api):
            def get(self, path):
                if path == f"/repos/{UP}/git/commits/{SHA_A}":
                    return {"sha": SHA_B}
                return super().get(path)

        with self.assertRaises(provisioning.ProvisionError) as raised:
            provisioning.preflight(Rewritten(), moved, OPEN)
        self.assertEqual(raised.exception.failure, "source_changed")
        # A read that fails is no definite failure.
        api = Api()
        api.fail_reads = True
        with self.assertRaises(collect.CollectError):
            provisioning.preflight(api, rec, OPEN)

    def test_a_recorded_fork_is_kept_and_never_created_again(self):
        rec = recorded()
        api = Api(head=SHA_A)
        plan = provisioning.preflight(api, rec, OPEN)
        self.assertEqual((plan["create"], plan["recorded"], plan["fork_id"]), (False, True, 2))
        plan = provisioning.create_or_reuse(api, None, plan)
        done = provisioning.initialize(api, plan)
        # Its branch keeps the head it has, whatever the base.
        self.assertEqual((done["status"], done["head_sha"]), ("provisioned", SHA_A))
        self.assertFalse(any(p.endswith("/git/refs") or p.endswith("/forks")
                             for _, p, _ in api.writes))
        # The recorded repository is gone: it is not created again.
        with self.assertRaises(provisioning.ProvisionError) as raised:
            provisioning.preflight(Api(exists=False), rec, OPEN)
        self.assertEqual(raised.exception.failure, "fork_mismatch")
        # Another repository took its name.
        with self.assertRaises(provisioning.ProvisionError) as raised:
            provisioning.preflight(Api(), recorded(repository_id=99), OPEN)
        self.assertEqual((raised.exception.failure, raised.exception.clash["case"]),
                         ("fork_mismatch", "id_changed"))
        # The record names a fork that is not the fork of its upstream.
        with self.assertRaises(provisioning.ProvisionError) as raised:
            provisioning.preflight(Api(), recorded(name="riseproject-upstreaming/other"), OPEN)
        self.assertEqual(raised.exception.failure, "fork_mismatch")
        # Its branch is gone: it is not created again either.
        missing = Api(head=None)
        with self.assertRaises(provisioning.ProvisionError) as raised:
            provisioning.initialize(missing, plan)
        self.assertEqual((raised.exception.failure, missing.writes, missing.head),
                         ("branch_conflict", [], None))

    def test_the_new_fork_is_polled_within_a_bound(self):
        rec = request()
        api = Api(exists=False)
        plan = provisioning.preflight(api, rec, OPEN)
        api.pending_reads = 3
        naps = []

        class Creator(Api):
            def write(inner, method, path, body):
                inner.writes.append((method, path))
                api.exists = True
                return api.fork()

        creator = Creator()
        done = provisioning.create_or_reuse(api, creator, plan, sleep=naps.append)
        self.assertEqual((done["created"], done["fork_id"]), (True, 2))
        self.assertEqual(naps, [provisioning.FORK_POLL_SECONDS] * 3)
        self.assertEqual(creator.writes, [("POST", f"/repos/{UP}/forks")])
        # A fork that never answers leaves the effect unknown: the next pass
        # finds and reuses it, and nothing is created twice.
        api = Api(exists=False)
        plan = provisioning.preflight(api, rec, OPEN)
        api.pending_reads = 10 ** 6
        naps, creator = [], Creator()
        with self.assertRaises(provisioning.ProvisionUnconfirmed):
            provisioning.create_or_reuse(api, creator, plan, sleep=naps.append)
        self.assertEqual(len(naps), provisioning.FORK_POLL_ATTEMPTS - 1)
        self.assertEqual(len(creator.writes), 1)
        self.assertLessEqual(provisioning.FORK_POLL_ATTEMPTS * provisioning.FORK_POLL_SECONDS, 300)
        api.pending_reads = 0
        again = provisioning.preflight(api, rec, OPEN)
        self.assertFalse(again["create"])
        self.assertFalse(provisioning.create_or_reuse(api, self, again)["created"])

    def test_a_fork_is_created_only_when_the_plan_says_so(self):
        rec = request()
        present = Api()
        plan = provisioning.preflight(present, rec, OPEN)
        gone = Api(exists=False)
        for creator in (gone, None):
            with self.assertRaises(provisioning.ProvisionError) as raised:
                provisioning.create_or_reuse(gone, creator, plan)
            self.assertEqual(raised.exception.failure, "fork_mismatch")
        self.assertEqual(gone.writes, [])
        with self.assertRaises(provisioning.ProvisionError):
            provisioning.create_or_reuse(gone, None, dict(plan, create=True))
        # The repository GitHub answers the creation with must be the fork.
        clash = Api(exists=False)
        clash.parent = 99
        with self.assertRaises(provisioning.ProvisionError) as raised:
            provisioning.create_or_reuse(clash, clash, dict(plan, create=True, fork_id=None))
        self.assertEqual(raised.exception.failure, "fork_mismatch")

    def test_settings_that_do_not_read_back_fail_definitely(self):
        rec = request()
        api = Api()
        plan = provisioning.preflight(api, rec, OPEN)

        class Stubborn(Api):
            def write(self, method, path, body):
                self.writes.append((method, path, body))
                return {}

        stubborn = Stubborn()
        stubborn.defaults = {"default_workflow_permissions": "write",
                             "can_approve_pull_request_reviews": True}
        with self.assertRaises(provisioning.ProvisionError) as raised:
            provisioning.initialize(stubborn, plan)
        self.assertEqual(raised.exception.failure, "settings")
        self.assertFalse(any(p.endswith("/git/refs") for _, p, _ in stubborn.writes))
        # A setting that differs is written narrowly and read back.
        loose = Api()
        loose.defaults = {"default_workflow_permissions": "write",
                          "can_approve_pull_request_reviews": True}
        loose.actions = {"enabled": True, "allowed_actions": "selected"}
        done = provisioning.initialize(loose, plan)
        self.assertEqual(done["status"], "provisioned")
        self.assertEqual(loose.defaults, {"default_workflow_permissions": "read",
                                          "can_approve_pull_request_reviews": False})

    def test_the_controller_begins_without_an_operation_or_a_model(self):
        rec = contribution(phase="queued", activity="idle", fork=None)
        rec["owners"] = {"primary": None, "backup": None, "submitter": None, "handoff_reviewer": None}
        args = dict(operations={}, consumed={}, projects={}, policy=OPEN,
                    inputs=controller.Inputs(now=datetime.fromisoformat(NOW), pressure=capacity.Pressure(ok=True)))
        tick = controller.tick(contributions={"c": rec}, **args)
        self.assertEqual(tick.requested_effects, [])
        self.assertEqual([r["kind"] for k, r in tick.staged if k == "events"], ["begin_provisioning"])
        self.assertEqual([r for k, r in tick.staged if k == "operations"], [])
        current = [r for k, r in tick.staged if k == "contributions"][-1]
        self.assertEqual((engine.state_key(current), current["active_operation_id"]),
                         ("queued.provisioning", None))
        self.assertIsNone(provisioning.refusal(current, OPEN))
        # Without the outcome of a pass, the request waits where it is: no
        # planning task is requested before the fork exists.
        again = controller.tick(contributions={"c": current}, **args)
        self.assertEqual((again.staged, again.requested_effects, again.report["provisioning"]),
                         ([], [], []))

    def test_verified_setup_advances_to_planning(self):
        rec = request()
        api = Api(exists=False)
        plan = provisioning.create_or_reuse(api, api, provisioning.preflight(api, rec, OPEN))
        done = provisioning.initialize(api, plan)
        outcome = provisioning.outcome(done, "provisioned")
        snap = reconcile.Snapshot({"c": rec}, {}, {}, {}, {})
        result = reconcile.tick(api, snap, policy=OPEN, now=datetime.fromisoformat(NOW), publications=[],
                                pressure=capacity.Pressure(ok=True), provision=outcome)
        self.assertEqual(result.report["provisioning"],
                         [{"contribution": rec["contribution_id"], "status": "provisioned",
                           "failure": None, "folded": True}])
        self.assertEqual([r["kind"] for k, r in result.staged if k == "events"][0], "provision_fork")
        # The first task after the fork exists is planning, never a patch.
        self.assertEqual(result.report["requested_effects"][0]["task"], "planning")
        final = [r for k, r in result.staged if k == "contributions"][-1]
        self.assertEqual(final["fork"], {"repository_id": 2, "name": FORK, "head_ref": "riscv64-dev",
                                         "head_sha": SHA_C, "pr_number": None})
        self.assertFalse(any(k == "operations" for k, _ in result.staged))

    def test_source_snapshots_bind_only_unspecified_fields(self):
        rec = contribution(phase="queued", activity="idle", fork=None)
        rec["upstream"]["repository_id"] = None
        rec["upstream"]["base_ref"] = None
        rec["upstream"]["base_sha"] = None
        source = {"repository_id": 1, "base_ref": "main", "base_sha": SHA_C}
        args = dict(contributions={"c": rec}, operations={}, consumed={}, projects={}, policy=OPEN,
                    inputs=controller.Inputs(now=datetime.fromisoformat(NOW), pressure=capacity.Pressure(ok=True), upstream_snapshots={UP: source}))
        tick = controller.tick(**args)
        bound = [r for k, r in tick.staged if k == "contributions"][-1]
        self.assertEqual(bound["upstream"], {"full_name": UP, **source})
        # Bound in this tick, the request begins provisioning in it too.
        self.assertEqual(engine.state_key(bound), "queued.provisioning")
        source["base_sha"] = SHA_A
        args["contributions"] = {"c": dict(bound, phase="planning", activity="idle",
                                           fork=contribution()["fork"])}
        next_tick = controller.tick(**args)
        current = [r for k, r in next_tick.staged if k == "contributions"][-1]
        self.assertEqual(current["upstream"]["base_sha"], SHA_C)


class HttpError(urllib.error.HTTPError):
    def __init__(self, code, headers=None):
        super().__init__("https://api.github.com/x", code, "x", headers or {}, None)


class TestOutcomes(unittest.TestCase):
    PLAN = {"contribution_id": "example--proj/12", "revision": 3, "base_sha": SHA_C}

    def test_each_class_of_failure(self):
        with unittest.mock.patch.dict("os.environ", {"GITHUB_RUN_ID": "77"}):
            out = provisioning.failure_outcome(
                self.PLAN, provisioning.ProvisionError("x", failure="branch_conflict"))
        self.assertEqual(out, self.PLAN | {"status": "failed", "failure": "branch_conflict",
                                           "reason": "x", "run_id": "77"})
        # A refusal attempted nothing: it is no outcome.
        self.assertIsNone(provisioning.failure_outcome(self.PLAN,
                                                       provisioning.ProvisionRefused("paused")))
        for error, code in ((provisioning.ProvisionUnconfirmed("HTTP 502"), "unconfirmed"),
                            (collect.CollectError("HTTP 502"), "read"),
                            (OSError("lost"), "error"), (KeyError("id"), "error")):
            with self.subTest(error=error):
                out = provisioning.failure_outcome(self.PLAN, error)
                self.assertEqual((out["status"], out["failure"]), ("temporary", code))
                self.assertIn(out["failure"], provisioning.TEMPORARY)
        # An unknown code is reported as `other`; the reason is bounded.
        out = provisioning.failure_outcome(
            self.PLAN, provisioning.ProvisionError("y" * 900, failure="nope"))
        self.assertEqual((out["status"], out["failure"]), ("failed", "other"))
        self.assertLessEqual(len(out["reason"]), 300)

    def test_a_provisioned_outcome_does_not_describe_the_fork(self):
        # The controller reads the fork and the branch back itself: what the
        # pass read is never what `provision_fork` records.
        done = self.PLAN | {"fork": FORK, "fork_id": 2, "head_sha": SHA_C}
        with unittest.mock.patch.dict("os.environ", {"GITHUB_RUN_ID": "77"}):
            out = provisioning.outcome(done, "provisioned")
        self.assertEqual(out, self.PLAN | {"status": "provisioned", "failure": None,
                                           "run_id": "77"})
        self.assertEqual(provisioning.outcome(self.PLAN, "temporary", failure="read")["failure"],
                         "read")
        # A token that could not be minted is no outcome: it fails the run.
        self.assertNotIn("token", provisioning.TEMPORARY)
        self.assertEqual(provisioning.OUTCOMES, ("provisioned", "failed", "temporary"))
        self.assertEqual(set(provisioning.TEMPORARY) & set(provisioning.FAILURES), set())

    def test_only_a_definite_refusal_of_a_write_is_definite(self):
        cases = {403: "write_refused", 404: "write_refused", 422: "write_refused",
                 500: None, 502: None, 429: None}
        for code, failure in cases.items():
            for headers in ({}, {"retry-after": "60"}, {"x-ratelimit-remaining": "0"}):
                if headers and code != 403:
                    continue
                api = provisioning.WriteApi("t")

                def opener(req, timeout=None, code=code, headers=headers):
                    raise HttpError(code, headers)
                api._open = opener
                with self.subTest(code=code, headers=headers), \
                        self.assertRaises(provisioning.ProvisionError) as raised:
                    api.write("PUT", f"/repos/{FORK}/actions/permissions", {})
                limited = bool(headers)
                if failure and not limited:
                    self.assertNotIsInstance(raised.exception, provisioning.ProvisionUnconfirmed)
                    self.assertEqual(raised.exception.failure, failure)
                    self.assertEqual(provisioning.failure_outcome(self.PLAN, raised.exception)["status"],
                                     "failed")
                else:
                    self.assertIsInstance(raised.exception, provisioning.ProvisionUnconfirmed)
                    self.assertEqual(provisioning.failure_outcome(self.PLAN, raised.exception)["status"],
                                     "temporary")

    def test_every_definite_failure_names_a_closed_code(self):
        tree = ast.parse(Path(provisioning.__file__).read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) \
                    and node.func.id == "ProvisionError":
                codes = [k.value.value for k in node.keywords if k.arg == "failure"]
                for code in codes:
                    self.assertIn(code, provisioning.FAILURES)

    def test_the_library_has_no_workflow_entry_point(self):
        for name in ("main", "validate_request", "read_request", "current_request",
                     "failure_receipt"):
            self.assertFalse(hasattr(provisioning, name), name)
        source = Path(provisioning.__file__).read_text()
        self.assertNotIn("__main__", source)
        self.assertNotIn("GITHUB_TOKEN", source)

    def test_the_failed_pass_is_folded_without_its_text(self):
        rec = request()
        api = Api(head=SHA_B)
        plan = provisioning.preflight(api, rec, OPEN)
        try:
            provisioning.initialize(api, plan)
        except provisioning.ProvisionError as error:
            outcome = provisioning.failure_outcome(plan, error)
        self.assertEqual((outcome["status"], outcome["failure"]), ("failed", "branch_conflict"))
        self.assertIn("never reset", outcome["reason"])
        snap = reconcile.Snapshot({"c": rec}, {}, {}, {}, {})
        result = reconcile.tick(api, snap, policy=OPEN, now=datetime.fromisoformat(NOW),
                                publications=[], pressure=capacity.Pressure(ok=True),
                                provision=outcome, observe=False)
        self.assertEqual([r for k, r in result.staged if k == "operations"], [])
        [event] = [r for k, r in result.staged if k == "events"]
        self.assertEqual((event["kind"], event["details"]["failure"]),
                         ("require_provisioning_intervention", "branch_conflict"))
        self.assertNotIn("never reset", json.dumps(event))
        waiting = [r for k, r in result.staged if k == "contributions"][-1]
        self.assertEqual(engine.state_key(waiting), "queued.waiting_human")
        self.assertEqual(waiting["pending_human_action"]["kind"], "provisioning_failed")
        self.assertNotIn("never reset", json.dumps(waiting))


class TestMovedBeforePlanning(unittest.TestCase):
    """Records stored by the pipeline that provisioned the fork after
    planning are read as records that are provisioned before it."""

    def pending(self, kind, counter):
        return {"kind": kind, "requested_at": NOW, "reminded_at": None, "escalated_at": None,
                "counter": counter}

    def stored(self, phase, activity, **over):
        rec = contribution(phase=phase, activity=activity, fork=None, plan_evidence_id="plan-1",
                           scope_paths=[".github/workflows/*"], scope_coverage_complete=True)
        rec.update(over)
        return rec

    def moved(self, rec):
        new, added, removed = engine.with_defaults(rec)
        schemas.validate("contribution", new)
        self.assertEqual(engine.invariant_problems(new), [], new)
        # Read again, it is unchanged.
        self.assertEqual(engine.with_defaults(new), (new, [], []))
        return new, added, removed

    def test_the_idle_state_of_the_retired_phase_is_queued(self):
        rec = self.stored("provisioning", "idle", active_operation_id="op-" + "1" * 24)
        new, added, removed = self.moved(rec)
        self.assertEqual(engine.state_key(new), "queued.idle")
        self.assertEqual((new["plan_evidence_id"], new["scope_paths"], new["admission_class"],
                          new["scope_coverage_complete"]), (None, None, None, False))
        self.assertIn("state provisioning.idle", removed)
        self.assertIn("state queued.idle", added)
        for name in ("plan_evidence_id", "scope_paths", "scope_coverage_complete"):
            self.assertIn(name, removed)
        # The open operation stays named until the controller closes it.
        self.assertEqual(new["active_operation_id"], rec["active_operation_id"])
        self.assertEqual((new["revision"], new["upstream"], new["tracking_issue"]),
                         (rec["revision"], rec["upstream"], rec["tracking_issue"]))

    def test_the_wait_of_the_retired_phase_keeps_a_resumable_pending_action(self):
        cases = (("provisioning_launch_exhausted", "operation_launch",
                  "provisioning_exhausted", "fork_provisioning"),
                 ("provisioning_operation_failed", None, "provisioning_failed", None),
                 ("base_branch_unavailable", "source_reads", "base_branch_unavailable",
                  "source_reads"),
                 ("upstream_unavailable", None, "upstream_unavailable", None))
        for kind, counter, new_kind, new_counter in cases:
            with self.subTest(kind=kind):
                rec = self.stored("provisioning", "waiting_human",
                                  pending_human_action=self.pending(kind, counter))
                new, added, removed = self.moved(rec)
                self.assertEqual(engine.state_key(new), "queued.waiting_human")
                self.assertEqual(new["pending_human_action"],
                                 self.pending(new_kind, new_counter))
                self.assertIsNone(new["plan_evidence_id"])
                if kind != new_kind:
                    self.assertIn(f"pending_human_action.kind {kind}", removed)
                    self.assertIn(f"pending_human_action.kind {new_kind}", added)
                self.assertIn((new_kind, new_counter), controller.PROVISIONING_WAITS)
                out = apply_command(new, commands.parse(
                    f'/upstreaming resume revision={new["revision"]} reason="fixed"'),
                    policy_=OPEN)
                self.assertEqual((out.accepted, out.verb, engine.state_key(out.record)),
                                 (True, "resume_provisioning", "queued.idle"), out.reason)

    def test_a_planning_state_without_a_fork_is_provisioned_first(self):
        task = holding_task(contribution(phase="planning", activity="agent_running"))[0]
        cases = {
            "planning.idle": self.stored("planning", "idle"),
            "planning.agent_running": dict(task, fork=None),
            "planning.waiting_human": self.stored(
                "planning", "waiting_human",
                pending_human_action=self.pending("planning_needs_clarification", None)),
        }
        for key, rec in cases.items():
            with self.subTest(state=key):
                self.assertEqual(engine.state_key(rec), key)
                new, added, removed = self.moved(rec)
                self.assertEqual(engine.state_key(new), "queued.idle")
                self.assertEqual((new["active_task"], new["pending_human_action"], new["fork"]),
                                 (None, None, None))
                self.assertIn(f"state {key}", removed)
                # The tick then begins its provisioning.
                tick = controller.tick(
                    contributions={"c": new}, operations={}, consumed={}, projects={}, policy=OPEN,
                    inputs=controller.Inputs(now=datetime.fromisoformat(NOW),
                                             pressure=capacity.Pressure(ok=True)))
                self.assertEqual([r["kind"] for k, r in tick.staged if k == "events"],
                                 ["begin_provisioning"])
                self.assertEqual(tick.requested_effects, [])

    def test_a_record_with_its_fork_or_in_another_phase_is_not_moved(self):
        for rec in (contribution(phase="planning", activity="idle"),
                    contribution(phase="queued", activity="idle", fork=None),
                    contribution(phase="queued", activity="provisioning", fork=None),
                    contribution(activity="fix_needed")):
            with self.subTest(state=engine.state_key(rec)):
                new, added, removed = engine.with_defaults(rec)
                self.assertEqual((engine.state_key(new), new["plan_evidence_id"], new["fork"]),
                                 (engine.state_key(rec), rec["plan_evidence_id"], rec["fork"]))
                self.assertFalse([name for name in removed if name.startswith("state ")])

    def test_a_record_parked_from_the_retired_phase_names_queued(self):
        rec = contribution(phase="parked", activity="idle", fork=None,
                           previous_phase="provisioning", parked_reason="x")
        new, added, removed = engine.with_defaults(rec)
        self.assertEqual((engine.state_key(new), new["previous_phase"]), ("parked.idle", "queued"))
        self.assertIn("previous_phase provisioning", removed)
        self.assertIn("previous_phase queued", added)
        schemas.validate("contribution", new)

    def test_the_removed_names_are_gone_from_the_table(self):
        states = set(lifecycle.LIFECYCLE)
        self.assertEqual({key for key in states if key.startswith("provisioning.")}, set())
        self.assertLessEqual({"queued.idle", "queued.provisioning", "queued.waiting_human"}, states)
        verbs = {edge.verb for edge in lifecycle.table_edges()}
        for verb in ("start_operation", "confirm_provisioning", "begin_planning",
                     "readmit_development"):
            self.assertNotIn(verb, verbs)
        for old, new in (("begin_planning", "begin_provisioning"),
                         ("begin_investigation", "begin_provisioning"),
                         ("readmit_development", "admit_development")):
            self.assertEqual(lifecycle.HISTORIC_NAMES[old], new)
            self.assertIn(new, verbs)
        self.assertEqual(lifecycle.find_edge("queued.provisioning", "provision_fork").target,
                         "planning.idle")


if __name__ == "__main__":
    unittest.main()
