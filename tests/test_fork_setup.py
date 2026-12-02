# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The provisioning pass of the controller workflow (``fork_setup``): each
step ends with an outcome the controller folds, never fails the job, and
never uses another token than the App token of the step."""
import contextlib
import io
import json
import os
import re
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

import capacity
import collect
import engine
import fork_setup
import provisioning
import reconcile
import state
from common import CONTROL_REPO
from tests.helpers import NOW, SHA_B, SHA_C, contribution, policy
from tests.test_provisioning import FORK, UP, Api, recorded, request

ROOT = Path(__file__).resolve().parents[1]
OPEN = policy(read_only=False)
TRUSTED = {"GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": CONTROL_REPO,
           "GITHUB_REF": "refs/heads/main", "GITHUB_RUN_ID": "77"}
# Tokens a step must never take in place of its App token.
OTHER_TOKENS = {"GITHUB_TOKEN": "workflow", "GH_TOKEN": "read"}


class World:
    """A checkout with the committed state, and the directory of the pass."""

    def __init__(self, test, *records, policy_=OPEN):
        directory = tempfile.TemporaryDirectory()
        test.addCleanup(directory.cleanup)
        self.root = Path(directory.name) / "repo"
        self.root.mkdir()
        (self.root / "policy.json").write_text(json.dumps(policy_))
        store = state.StateStore(self.root, policy_)
        for record in records:
            store.stage("contributions", record)
        if records:
            store.write_staged()
        self.dir = Path(directory.name) / "provisioning"
        self.output = Path(directory.name) / "output"
        self.output.write_text("")

    def run(self, step, *args, env=None, **kwargs):
        """One step, with the outputs it wrote for the workflow."""
        self.output.write_text("")
        values = dict(TRUSTED, GITHUB_OUTPUT=str(self.output), **(env or {}))
        with mock.patch.dict(os.environ, values, clear=True), \
                contextlib.redirect_stdout(io.StringIO()):
            result = step(*args, **kwargs)
        outputs = dict(line.split("=", 1) for line in self.output.read_text().splitlines())
        return result, outputs

    def select(self, reader, **kwargs):
        return self.run(fork_setup.select, self.root, self.dir, reader, **kwargs)

    def create(self, reader=None, creator=None, **kwargs):
        return self.run(fork_setup.create, self.dir, reader, creator, **kwargs)

    def initialize(self, api=None, **kwargs):
        return self.run(fork_setup.initialize, self.dir, api, **kwargs)

    def plan(self):
        return json.loads((self.dir / fork_setup.PLAN).read_text())

    def outcome(self):
        path = self.dir / fork_setup.OUTCOME
        return json.loads(path.read_text()) if path.exists() else None


class TestSelect(unittest.TestCase):
    def test_no_request_is_due(self):
        idle = contribution(phase="queued", activity="idle", fork=None)
        for world in (World(self), World(self, idle), World(self, dict(request(), paused=True)),
                      World(self, request(), policy_=policy(read_only=True))):
            api = Api()
            api.get = self.fail
            self.assertEqual(world.select(api), (False, {"proceed": "false", "create": "false"}))
            self.assertFalse(world.dir.exists())

    def test_a_fork_that_does_not_exist_is_planned_for_creation(self):
        rec = request()
        world = World(self, rec)
        api = Api(exists=False)
        self.assertEqual(world.select(api), (True, {"proceed": "true", "create": "true",
                                                    "fork_name": "proj"}))
        plan = world.plan()
        self.assertEqual({k: plan[k] for k in ("contribution_id", "revision", "base_sha", "fork",
                                               "create", "recorded", "upstream")},
                         {"contribution_id": rec["contribution_id"], "revision": rec["revision"],
                          "base_sha": SHA_C, "fork": FORK, "create": True, "recorded": False,
                          "upstream": UP})
        self.assertIsNone(world.outcome())
        self.assertEqual(api.writes, [])

    def test_an_existing_fork_is_reused_without_the_creation_token(self):
        world = World(self, request())
        self.assertEqual(world.select(Api()), (True, {"proceed": "true", "create": "false",
                                                      "fork_name": "proj"}))
        self.assertEqual((world.plan()["create"], world.plan()["fork_id"]), (False, 2))

    def test_one_request_a_pass_the_least_failed_first(self):
        failing = request(contribution_id="a--a/1")
        failing["budget"] = dict(failing["budget"], fork_provisioning=2)
        world = World(self, failing, request())
        world.select(Api())
        self.assertEqual(world.plan()["contribution_id"], request()["contribution_id"])

    def test_a_clash_ends_the_pass_with_a_definite_outcome(self):
        rec = request()
        world = World(self, rec)
        api = Api()
        api.parent = 99
        self.assertEqual(world.select(api), (False, {"proceed": "false", "create": "false"}))
        out = world.outcome()
        self.assertEqual({k: out[k] for k in ("contribution_id", "revision", "base_sha", "status",
                                              "failure", "run_id")},
                         {"contribution_id": rec["contribution_id"], "revision": rec["revision"],
                          "base_sha": SHA_C, "status": "failed", "failure": "fork_mismatch",
                          "run_id": "77"})
        self.assertEqual(out["clash"], {"case": "other_network", "fork": FORK, "parent": UP})
        self.assertFalse((world.dir / fork_setup.PLAN).exists())

    def test_a_failed_read_ends_the_pass_with_a_temporary_outcome(self):
        world = World(self, request())
        api = Api()
        api.fail_reads = True
        self.assertEqual(world.select(api)[0], False)
        out = world.outcome()
        self.assertEqual((out["status"], out["failure"]), ("temporary", "read"))

        class Broken(Api):
            def get(self, path):
                raise KeyError("id")

        world = World(self, request())
        self.assertEqual(world.select(Broken())[0], False)
        self.assertEqual((world.outcome()["status"], world.outcome()["failure"]),
                         ("temporary", "error"))

    def test_a_recorded_fork_that_disappeared_is_never_planned_for_creation(self):
        world = World(self, recorded())
        self.assertEqual(world.select(Api(exists=False))[1], {"proceed": "false", "create": "false"})
        self.assertEqual((world.outcome()["status"], world.outcome()["failure"]),
                         ("failed", "fork_mismatch"))


class TestCreate(unittest.TestCase):
    def selected(self, api):
        world = World(self, request())
        self.assertTrue(world.select(api)[0])
        return world

    def test_the_fork_is_created_with_the_creation_token_only(self):
        api = Api(exists=False)
        world = self.selected(api)
        tokens = []

        def writer(token):
            tokens.append(token)
            return api

        with mock.patch.object(provisioning, "WriteApi", writer), \
                mock.patch.object(collect, "Api", lambda **kwargs: api):
            result = world.create(env=dict(OTHER_TOKENS, UPSTREAMING_CREATION_TOKEN="creation",
                                           UPSTREAMING_FORK_TOKEN="fork"))
        self.assertEqual(result, (True, {"proceed": "true"}))
        self.assertEqual(tokens, ["creation"])
        self.assertEqual([p for _m, p, _b in api.writes], [f"/repos/{UP}/forks"])
        self.assertEqual((world.plan()["created"], world.plan()["fork_id"]), (True, 2))
        self.assertIsNone(world.outcome())

    def test_a_missing_token_is_a_temporary_failure_and_no_other_token_is_used(self):
        api = Api(exists=False)
        world = self.selected(api)
        for env in (OTHER_TOKENS, dict(OTHER_TOKENS, UPSTREAMING_CREATION_TOKEN=""),
                    dict(OTHER_TOKENS, UPSTREAMING_FORK_TOKEN="fork")):
            with self.subTest(env=sorted(env)), \
                    mock.patch.object(provisioning, "WriteApi", self.fail), \
                    mock.patch.object(collect, "Api", self.fail):
                self.assertEqual(world.create(env=env), (False, {"proceed": "false"}))
                out = world.outcome()
                self.assertEqual((out["status"], out["failure"], out["contribution_id"],
                                  out["revision"], out["base_sha"]),
                                 ("temporary", "token", request()["contribution_id"],
                                  request()["revision"], SHA_C))
        self.assertEqual((api.writes, api.exists), ([], False))

    def test_a_fork_that_does_not_answer_is_a_temporary_failure(self):
        api = Api(exists=False)
        world = self.selected(api)
        api.pending_reads = 10 ** 6
        with mock.patch.object(provisioning, "FORK_POLL_SECONDS", 0):
            self.assertEqual(world.create(api, api), (False, {"proceed": "false"}))
        self.assertEqual((world.outcome()["status"], world.outcome()["failure"]),
                         ("temporary", "unconfirmed"))
        self.assertNotIn("created", world.plan())

    def test_a_refused_creation_is_a_definite_failure(self):
        api = Api(exists=False)
        world = self.selected(api)

        class Refusing(Api):
            def write(self, method, path, body):
                raise provisioning.ProvisionError("HTTP 403", failure="write_refused")

        self.assertEqual(world.create(api, Refusing()), (False, {"proceed": "false"}))
        self.assertEqual((world.outcome()["status"], world.outcome()["failure"]),
                         ("failed", "write_refused"))


class TestInitialize(unittest.TestCase):
    def created(self, api, rec=None):
        world = World(self, rec or request())
        self.assertTrue(world.select(api)[0])
        if world.plan()["create"]:
            self.assertTrue(world.create(api, api)[0])
        return world

    def test_the_fork_is_set_up_with_the_fork_token_only(self):
        api = Api(exists=False)
        world = self.created(api)
        tokens = []

        def writer(token):
            tokens.append(token)
            return api

        with mock.patch.object(provisioning, "WriteApi", writer):
            result = world.initialize(env=dict(OTHER_TOKENS, UPSTREAMING_CREATION_TOKEN="creation",
                                               UPSTREAMING_FORK_TOKEN="fork"))
        self.assertEqual(result, (True, {}))
        self.assertEqual(tokens, ["fork"])
        self.assertEqual(world.outcome(), {
            "contribution_id": request()["contribution_id"], "revision": request()["revision"],
            "base_sha": SHA_C, "status": "provisioned", "failure": None, "run_id": "77"})
        self.assertEqual(api.head, SHA_C)

    def test_a_missing_token_is_a_temporary_failure_and_no_other_token_is_used(self):
        api = Api()
        world = self.created(api)
        for env in (OTHER_TOKENS, dict(OTHER_TOKENS, UPSTREAMING_FORK_TOKEN=""),
                    dict(OTHER_TOKENS, UPSTREAMING_CREATION_TOKEN="creation")):
            with self.subTest(env=sorted(env)), \
                    mock.patch.object(provisioning, "WriteApi", self.fail):
                self.assertEqual(world.initialize(env=env)[0], False)
                self.assertEqual((world.outcome()["status"], world.outcome()["failure"]),
                                 ("temporary", "token"))
        self.assertEqual((api.writes, api.head), ([], None))

    def test_existing_work_is_never_reset(self):
        api = Api(head=SHA_B)
        world = self.created(api)
        self.assertEqual(world.initialize(api)[0], False)
        out = world.outcome()
        self.assertEqual((out["status"], out["failure"]), ("failed", "branch_conflict"))
        self.assertEqual((api.writes, api.head), ([], SHA_B))

    def test_a_write_whose_answer_is_lost_is_a_temporary_failure(self):
        class Lost(Api):
            def write(self, method, path, body):
                if path.endswith("/git/refs"):
                    raise provisioning.ProvisionUnconfirmed("HTTP 502")
                return super().write(method, path, body)

        api = Lost()
        world = self.created(api)
        self.assertEqual(world.initialize(api)[0], False)
        self.assertEqual((world.outcome()["status"], world.outcome()["failure"]),
                         ("temporary", "unconfirmed"))

    def test_a_recorded_fork_keeps_its_head(self):
        rec = recorded()
        api = Api(head=rec["fork"]["head_sha"])
        world = self.created(api, rec)
        self.assertEqual(world.initialize(api)[0], True)
        self.assertEqual(world.outcome()["status"], "provisioned")
        self.assertFalse(any(p.endswith("/git/refs") for _m, p, _b in api.writes))


class TestPass(unittest.TestCase):
    def fold(self, rec, api, outcome):
        snap = reconcile.Snapshot({"c": rec}, {}, {}, {}, {})
        return reconcile.tick(api, snap, policy=OPEN, now=datetime.fromisoformat(NOW),
                              publications=[], pressure=capacity.Pressure(ok=True),
                              provision=outcome, observe=False)

    def test_the_outcome_of_a_whole_pass_is_folded_by_the_same_run(self):
        rec = request()
        api = Api(exists=False)
        world = World(self, rec)
        self.assertTrue(world.select(api)[0])
        self.assertTrue(world.create(api, api)[0])
        self.assertTrue(world.initialize(api)[0])
        outcome = reconcile._provision_outcome(str(world.dir / fork_setup.OUTCOME))
        result = self.fold(rec, api, outcome)
        self.assertEqual([r["kind"] for k, r in result.staged if k == "events"][0], "provision_fork")
        final = [r for k, r in result.staged if k == "contributions"][-1]
        self.assertEqual((final["phase"], final["fork"]["name"], final["fork"]["head_sha"]),
                         ("planning", FORK, SHA_C))

    def test_a_missing_token_is_charged_and_tried_again(self):
        rec = request()
        api = Api()
        world = World(self, rec)
        world.select(api)
        with mock.patch.object(provisioning, "WriteApi", self.fail):
            world.initialize(env=OTHER_TOKENS)
        result = self.fold(rec, api, world.outcome())
        [event] = [r for k, r in result.staged if k == "events"]
        self.assertEqual((event["kind"], event["details"]["failure"], event["details"]["charged"]),
                         ("record_provisioning_failure", "token", ["fork_provisioning"]))
        [kept] = [r for k, r in result.staged if k == "contributions"]
        self.assertEqual((engine.state_key(kept), kept["budget"]["fork_provisioning"]),
                         ("queued.provisioning", 1))
        # The next pass selects the request again.
        again = World(self, kept)
        self.assertTrue(again.select(api)[0])


class TestMain(unittest.TestCase):
    def main(self, argv, env):
        with mock.patch.dict(os.environ, env, clear=True), \
                contextlib.redirect_stdout(io.StringIO()):
            return fork_setup.main(argv)

    def test_only_a_trusted_run_on_main_mutates_a_fork(self):
        world = World(self, request())
        argv = ["select", "--root", str(world.root), "--dir", str(world.dir)]
        for name, value in (("GITHUB_ACTIONS", "false"), ("GITHUB_REPOSITORY", "someone/fork"),
                            ("GITHUB_REF", "refs/heads/feature"), ("GITHUB_REF", None)):
            env = dict(TRUSTED, **{name: value})
            if value is None:
                del env[name]
            with self.subTest(name=name, value=value), \
                    mock.patch.object(collect, "Api", self.fail), \
                    self.assertRaises(provisioning.ProvisionError):
                self.main(argv, env)
            self.assertFalse(world.dir.exists())

    def test_every_step_exits_zero_with_its_outcome(self):
        world = World(self, request())
        api = Api(head=SHA_B)
        directory = ["--dir", str(world.dir)]
        with mock.patch.object(collect, "Api", lambda **kwargs: api), \
                mock.patch.object(provisioning, "WriteApi", lambda token: api):
            self.assertEqual(self.main(["select", "--root", str(world.root), *directory], TRUSTED), 0)
            self.assertEqual(self.main(["create", *directory],
                                       dict(TRUSTED, UPSTREAMING_CREATION_TOKEN="c")), 0)
            # A definite failure and a missing token end the step, not the job.
            self.assertEqual(self.main(["initialize", *directory], TRUSTED), 0)
            self.assertEqual(world.outcome()["failure"], "token")
            self.assertEqual(self.main(["initialize", *directory],
                                       dict(TRUSTED, UPSTREAMING_FORK_TOKEN="f")), 0)
            self.assertEqual((world.outcome()["status"], world.outcome()["failure"]),
                             ("failed", "branch_conflict"))
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            self.main(["preflight", *directory], TRUSTED)

    def test_the_module_reads_no_other_token(self):
        source = (ROOT / "fork_setup.py").read_text()
        for name in ("GITHUB_TOKEN", "GH_TOKEN", "github.token"):
            self.assertNotIn(name, source)
        self.assertEqual(sorted(set(re.findall(r'"(UPSTREAMING_[A-Z_]+)"', source))),
                         ["UPSTREAMING_CREATION_TOKEN", "UPSTREAMING_FORK_TOKEN"])


if __name__ == "__main__":
    unittest.main()
