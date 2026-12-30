# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The provisioning pass of the reconciler (``provisioning.run``): it ends
with an outcome the controller folds, mints its own App tokens once, and
never uses another token than the one it minted."""
import io
import json
import os
import unittest
import urllib.error
from datetime import datetime
from pathlib import Path
from unittest import mock

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from pipeline import app_token, provisioning, tokens
from pipeline import tick as tick_module
from pipeline.common import CONTROL_REPO, FORK_ORG
from tests import helpers
from tests.helpers import NOW, SHA_B, SHA_C, contribution, policy
from tests.test_provisioning import FORK, UP, Api, recorded, request

ROOT = Path(__file__).resolve().parents[1]
OPEN = policy(read_only=False)
TRUSTED = {"GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": CONTROL_REPO,
           "GITHUB_REF": "refs/heads/main", "GITHUB_RUN_ID": "77"}
APP = {"RISEPROJECT_UPSTREAMING_APP_CLIENT_ID": "client",
       "RISEPROJECT_UPSTREAMING_APP_PRIVATE_KEY": "key"}
# Tokens a pass must never take in place of an App token.
OTHER_TOKENS = {"GITHUB_TOKEN": "workflow", "GH_TOKEN": "read"}


class Pass:
    """One pass over ``records`` against ``api``, with the mints it asked for
    and the token each write API was built with."""

    def __init__(self, api, *records, policy_=OPEN, mint=None, others=()):
        self.mints, self.tokens = [], []

        def default_mint(permissions, repositories):
            self.mints.append((permissions, repositories))
            return f"token-{len(self.mints)}"

        def writer(token):
            self.tokens.append(token)
            return api

        with mock.patch.object(provisioning, "WriteApi", writer), \
                mock.patch.dict(os.environ, {"GITHUB_RUN_ID": "77"}):
            self.outcomes = provisioning.run(api, records, policy_, mint or default_mint,
                                             sleep=lambda _s: None, others=others)
        # The outcome of the one request of a pass over one request.
        self.outcome = next(iter(self.outcomes.values()), None)


class TestRun(unittest.TestCase):
    def test_no_request_is_due(self):
        idle = contribution(phase="queued", activity="idle", fork=None)
        for records, policy_ in (((), OPEN), ((idle,), OPEN), ((dict(request(), paused=True),), OPEN),
                                 ((request(),), policy(read_only=True))):
            api = Api()
            api.get = self.fail
            done = Pass(api, *records, policy_=policy_, mint=self.fail)
            self.assertIsNone(done.outcome)

    def test_an_absent_fork_is_created_and_set_up_with_separate_tokens(self):
        rec = request()
        api = Api(exists=False)
        done = Pass(api, rec)
        self.assertEqual(done.outcome, {
            "contribution_id": rec["contribution_id"], "revision": rec["revision"],
            "base_sha": SHA_C, "status": "provisioned", "failure": None, "run_id": "77"})
        # The creation token names no repository and writes to none; the
        # fork token is restricted to the one fork.
        self.assertEqual(done.mints, [
            ({"contents": "read", "repository_creation": "write"}, None),
            ({"contents": "write", "workflows": "write", "actions": "write",
              "administration": "write"}, ["example--proj"])])
        self.assertEqual(done.tokens, ["token-1", "token-2"])
        self.assertEqual(api.writes[0][1], f"/repos/{UP}/forks")
        self.assertEqual(api.head, SHA_C)

    def test_an_existing_fork_is_reused_without_the_creation_token(self):
        api = Api()
        done = Pass(api, request())
        self.assertEqual(done.outcome["status"], "provisioned")
        self.assertEqual([repositories for _p, repositories in done.mints], [["example--proj"]])
        self.assertFalse(any(p.endswith("/forks") for _m, p, _b in api.writes))

    def test_every_due_request_is_provisioned_in_one_pass(self):
        """No request waits for another: the pass provisions each due one,
        and mints the fork token of each."""
        records = [request(contribution_id=f"p{n}--proj/{n}") for n in (1, 2, 3)]

        def preflight(_api, record, _policy):
            n = record["contribution_id"][1]
            return {"contribution_id": record["contribution_id"], "revision": record["revision"],
                    "base_sha": SHA_C, "fork": f"org/proj{n}", "fork_name": f"proj{n}",
                    "recorded": False, "create": n != "1"}

        created = []

        def start(_reader, creator, plan):
            created.append((plan["fork"], creator is not None))
            return dict(plan, created=plan["create"]), plan["create"]

        waited = []

        def wait(_reader, plans, sleep):
            waited.append([plan["fork"] for plan in plans])
            return {plan["fork"]: None for plan in plans}

        with mock.patch.multiple(provisioning, preflight=preflight, start=start,
                                 wait_for_forks=wait, initialize=lambda _api, plan: plan):
            done = Pass(Api(), *records)
        self.assertEqual(set(done.outcomes), {r["contribution_id"] for r in records})
        self.assertEqual({o["status"] for o in done.outcomes.values()}, {"provisioned"})
        # The forks it creates are waited for together, once.
        self.assertEqual(created, [("org/proj1", False), ("org/proj2", True), ("org/proj3", True)])
        self.assertEqual(waited, [["org/proj2", "org/proj3"]])
        # One creation token serves the pass; each fork has its own token.
        self.assertEqual([repositories for _p, repositories in done.mints],
                         [None, ["proj1"], ["proj2"], ["proj3"]])

    def test_two_requests_of_one_pass_never_share_a_fork(self):
        """The later request of the same upstream is left for the next pass,
        which finds the fork used by the first (``branch_user``)."""
        later = dict(request(contribution_id="example--proj/99"), created_at="2026-12-01T00:00:00+00:00")
        done = Pass(Api(), request(), later)
        self.assertEqual(list(done.outcomes), [request()["contribution_id"]])
        self.assertEqual(len(done.mints), 1)

    def test_a_clash_is_a_definite_outcome_and_mints_nothing(self):
        api = Api()
        api.parent = 99
        done = Pass(api, request(), mint=self.fail)
        self.assertEqual((done.outcome["status"], done.outcome["failure"]),
                         ("failed", "fork_mismatch"))
        self.assertEqual(done.outcome["clash"],
                         {"case": "other_network", "fork": FORK, "parent": UP})

    def test_a_failed_read_is_a_temporary_outcome(self):
        api = Api()
        api.fail_reads = True
        done = Pass(api, request(), mint=self.fail)
        self.assertEqual((done.outcome["status"], done.outcome["failure"]), ("temporary", "read"))

        class Broken(Api):
            def get(self, path):
                raise KeyError("id")

        done = Pass(Broken(), request(), mint=self.fail)
        self.assertEqual((done.outcome["status"], done.outcome["failure"]), ("temporary", "error"))

    def test_a_recorded_fork_that_disappeared_is_never_created_again(self):
        done = Pass(Api(exists=False), recorded(), mint=self.fail)
        self.assertEqual((done.outcome["status"], done.outcome["failure"]),
                         ("failed", "fork_mismatch"))

    def test_a_fork_that_does_not_answer_is_a_temporary_failure(self):
        api = Api(exists=False)
        api.pending_reads = 10 ** 6
        with mock.patch.object(provisioning, "FORK_POLL_SECONDS", 0):
            done = Pass(api, request())
        self.assertEqual((done.outcome["status"], done.outcome["failure"]),
                         ("temporary", "unconfirmed"))
        # The fork token is not minted for a fork that did not answer.
        self.assertEqual(len(done.mints), 1)

    def test_a_refused_creation_is_a_definite_failure(self):
        class Refusing(Api):
            def write(self, method, path, body):
                raise provisioning.ProvisionError("HTTP 403", failure="write_refused")

        done = Pass(Refusing(exists=False), request())
        self.assertEqual((done.outcome["status"], done.outcome["failure"]),
                         ("failed", "write_refused"))

    def test_the_branch_of_an_earlier_generation_is_moved_and_its_head_recorded(self):
        rec = request()
        api = Api(head=SHA_B)
        done = Pass(api, rec)
        self.assertEqual((done.outcome["status"], done.outcome["replaced_head"], api.head),
                         ("provisioned", SHA_B, SHA_C))
        snap = tick_module.Snapshot({"c": rec}, {}, {})
        result = tick_module.tick(api, snap, policy=OPEN, now=datetime.fromisoformat(NOW),
                                publications=[],
                                act=helpers.act(helpers.provisions(done.outcome)), observe=False)
        event = [r for k, r in result.staged if k == "events"][0]
        self.assertEqual((event["kind"], event["details"]["replaced_head"],
                          event["details"]["head"]), ("provision_fork", SHA_B, SHA_C))
        final = [r for k, r in result.staged if k == "contributions"][-1]
        self.assertEqual((final["phase"], final["fork"]["head_sha"]), ("planning", SHA_C))

    def test_the_workflows_still_to_disable_are_recorded_with_the_fork(self):
        rec, path = request(), ".github/workflows/upload.yml"
        api = Api()
        with mock.patch.object(provisioning, "configure_inherited_workflows", return_value={
                "enabled": [], "disabled": [], "unregistered": [path], "to_disable": [path]}):
            done = Pass(api, rec)
        self.assertEqual(done.outcome["unregistered_unsafe"], [path])
        result = tick_module.tick(api, tick_module.Snapshot({"c": rec}, {}, {}), policy=OPEN,
                                now=datetime.fromisoformat(NOW), publications=[],
                                act=helpers.act(helpers.provisions(done.outcome)), observe=False)
        event = [r for k, r in result.staged if k == "events"][0]
        self.assertEqual((event["kind"], event["details"]["workflows_to_disable"]),
                         ("provision_fork", [path]))
        final = [r for k, r in result.staged if k == "contributions"][-1]
        self.assertEqual((final["phase"], final["workflows_to_disable"]), ("planning", [path]))

    def test_the_branch_another_contribution_develops_on_is_never_moved(self):
        other = contribution(contribution_id="other--proj/9", activity="fix_needed")
        other["fork"] = dict(other["fork"], name=FORK)
        api = Api(head=SHA_B)
        done = Pass(api, request(), other)
        self.assertEqual((done.outcome["status"], done.outcome["failure"]),
                         ("failed", "branch_conflict"))
        self.assertEqual((api.writes, api.head), ([], SHA_B))
        # Once that contribution is parked, the branch is free.
        done = Pass(api, request(), dict(other, phase="parked", activity="idle"))
        self.assertEqual((done.outcome["status"], api.head), ("provisioned", SHA_C))

    def test_a_fork_whose_git_data_is_not_readable_is_a_temporary_failure(self):
        api = Api()
        api.unpopulated_reads = 1
        done = Pass(api, request())
        self.assertEqual((done.outcome["status"], done.outcome["failure"]),
                         ("temporary", "unconfirmed"))
        # Nothing is minted for it and nothing is written to it.
        self.assertEqual((done.mints, api.writes), ([], []))

    def test_a_write_whose_answer_is_lost_is_a_temporary_failure(self):
        class Lost(Api):
            def write(self, method, path, body):
                if path.endswith("/git/refs"):
                    raise provisioning.ProvisionUnconfirmed("HTTP 502")
                return super().write(method, path, body)

        done = Pass(Lost(), request())
        self.assertEqual((done.outcome["status"], done.outcome["failure"]),
                         ("temporary", "unconfirmed"))

    def test_a_recorded_fork_keeps_its_head(self):
        rec = recorded()
        api = Api(head=rec["fork"]["head_sha"])
        done = Pass(api, rec)
        self.assertEqual(done.outcome["status"], "provisioned")
        self.assertFalse(any(p.endswith("/git/refs") for _m, p, _b in api.writes))

    def test_a_failed_mint_is_no_outcome_and_nothing_is_written(self):
        def failing(permissions, repositories):
            raise app_token.MintError("HTTP 401")

        for api in (Api(exists=False), Api()):
            with self.subTest(exists=api.exists), self.assertRaises(app_token.MintError):
                Pass(api, request(), mint=failing)
            self.assertEqual((api.writes, api.head), ([], None))

    def test_the_outcome_of_a_pass_is_folded_by_the_same_run(self):
        rec = request()
        api = Api(exists=False)
        outcome = Pass(api, rec).outcome
        snap = tick_module.Snapshot({"c": rec}, {}, {})
        result = tick_module.tick(api, snap, policy=OPEN, now=datetime.fromisoformat(NOW),
                                publications=[],
                                act=helpers.act(helpers.provisions(outcome)), observe=False)
        self.assertEqual([r["kind"] for k, r in result.staged if k == "events"][0], "provision_fork")
        final = [r for k, r in result.staged if k == "contributions"][-1]
        self.assertEqual((final["phase"], final["fork"]["name"], final["fork"]["head_sha"]),
                         ("planning", FORK, SHA_C))


class TestReconcilerPass(unittest.TestCase):
    """``tick.remote_effects``: with what the provisioning runs."""

    def run_pass(self, env, api, **patches):
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.multiple(provisioning, **patches) if patches else mock.patch.dict({}):
            out, _effects = helpers.remote_effects(api, [request()], OPEN, tokens.fork_minter())
            return next(iter(out.values()), None), dict(os.environ)

    def test_the_tokens_are_minted_from_the_fork_organization_app_only(self):
        api = Api(exists=False)
        mints = []

        def mint(client_id, private_key, owner, *, permissions, repositories=None):
            mints.append((client_id, private_key, owner, repositories))
            return "minted"

        minted = []
        with mock.patch.object(app_token, "mint", mint):
            out, left = self.run_pass(dict(TRUSTED, **APP, **OTHER_TOKENS), api,
                                      WriteApi=lambda token: minted.append(token) or api)
        self.assertEqual(out["status"], "provisioned")
        self.assertEqual(mints, [("client", "key", FORK_ORG, None),
                                 ("client", "key", FORK_ORG, ["example--proj"])])
        self.assertEqual(minted, ["minted", "minted"])
        # The App's key leaves the environment.
        self.assertFalse(set(APP) & set(left))

    def test_missing_credentials_fail_the_run_and_no_other_token_is_used(self):
        api = Api()
        with self.assertRaisesRegex(app_token.MintError, "not set"):
            self.run_pass(dict(TRUSTED, **OTHER_TOKENS), api, WriteApi=self.fail)
        self.assertEqual(api.writes, [])

    def test_the_request_of_another_issue_keeps_its_fork(self):
        """Each issue is provisioned on its own: the records of the others
        say which fork is taken."""
        other = contribution(contribution_id="other--proj/9", activity="fix_needed")
        other["fork"] = dict(other["fork"], name=FORK)
        api = Api(head=SHA_B)
        out = Pass(api, request(), others=[other]).outcome
        self.assertEqual((out["status"], out["failure"]), ("failed", "branch_conflict"))
        self.assertEqual(api.writes, [])

    def test_of_two_requests_for_one_fork_the_older_goes_first(self):
        old = request()
        young = dict(request(), contribution_id="other--proj/9",
                     created_at="2099-01-01T00:00:00+00:00")
        api = Api()
        self.assertEqual(provisioning.run(api, [young], OPEN, self.fail, others=[old]), {})
        self.assertEqual(api.writes, [])
        self.assertFalse(provisioning.yields(old, [young], OPEN))
        # An archived request is not provisioned: none waits for it.
        archived = {**old, "tracking_issue": {**old["tracking_issue"], "archived": True}}
        self.assertFalse(provisioning.yields(young, [archived], OPEN))

    def test_the_tick_takes_its_credentials_out_of_the_environment(self):
        source = (ROOT / "pipeline/tick.py").read_text()
        command = source[source.index("def load("):]
        self.assertEqual(command.count("fork_minter()"), 1)
        self.assertEqual(command.count('collect.Api(os.environ["GH_TOKEN"])'), 1)
        self.assertNotIn("UPSTREAMING_ISSUE_TOKEN", source)
        # Before any tracking issue is ticked.
        self.assertLess(command.index("fork_minter()"), command.index("ThreadPoolExecutor("))
        self.assertNotIn("GITHUB_TOKEN", source)

    def test_the_pass_reads_no_other_token(self):
        for name in ("pipeline/provisioning.py", "pipeline/app_token.py"):
            source = (ROOT / name).read_text()
            for token in ("GITHUB_TOKEN", "GH_TOKEN", "github.token"):
                self.assertNotIn(token, source, name)


class Answer(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class TestMint(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.private = key.private_bytes(serialization.Encoding.PEM,
                                        serialization.PrivateFormat.TraditionalOpenSSL,
                                        serialization.NoEncryption()).decode()
        cls.public = key.public_key()

    def opener(self, answers):
        self.requests = []

        def open_(request, timeout):
            self.requests.append(request)
            answer = answers[len(self.requests) - 1]
            if isinstance(answer, int):
                raise urllib.error.HTTPError(request.full_url, answer, "refused", {}, None)
            return Answer(json.dumps(answer).encode())

        return open_

    def test_one_token_with_exactly_the_permissions_and_repositories(self):
        token = app_token.mint(
            "client", self.private, "org", permissions={"contents": "write"},
            repositories=["proj"], now=lambda: 1000,
            opener=self.opener([{"id": 7}, {"token": "ghs_x"}]))
        self.assertEqual(token, "ghs_x")
        installation, create = self.requests
        self.assertEqual((installation.get_method(), installation.full_url),
                         ("GET", "https://api.github.com/orgs/org/installation"))
        self.assertEqual((create.get_method(), create.full_url),
                         ("POST", "https://api.github.com/app/installations/7/access_tokens"))
        self.assertEqual(json.loads(create.data),
                         {"permissions": {"contents": "write"}, "repositories": ["proj"]})
        bearer = create.get_header("Authorization").removeprefix("Bearer ")
        claims = jwt.decode(bearer, self.public, algorithms=["RS256"],
                            options={"verify_exp": False, "verify_iat": False})
        self.assertEqual(claims, {"iss": "client", "iat": 940, "exp": 1540})

    def test_no_repository_is_named_for_the_creation_token(self):
        app_token.mint("client", self.private, "org", permissions={"contents": "read"},
                       opener=self.opener([{"id": 7}, {"token": "ghs_x"}]))
        self.assertEqual(json.loads(self.requests[1].data), {"permissions": {"contents": "read"}})

    def test_a_mint_is_tried_once_and_every_failure_raises(self):
        for answers, calls in (([401], 1), ([{"id": 7}, 422], 2), ([{}], 1),
                               ([{"id": 7}, {"token": ""}], 2)):
            with self.subTest(answers=answers), self.assertRaises(app_token.MintError):
                app_token.mint("client", self.private, "org", permissions={},
                               opener=self.opener(answers))
            self.assertEqual(len(self.requests), calls)
        for client, key in (("", self.private), ("client", ""), ("client", "not a key")):
            with self.subTest(client=client), self.assertRaises(app_token.MintError):
                app_token.mint(client, key, "org", permissions={}, opener=self.fail)

    def test_the_token_is_masked_in_the_run_log(self):
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}), mock.patch("sys.stdout", out):
            app_token.mint("client", self.private, "org", permissions={},
                           opener=self.opener([{"id": 7}, {"token": "ghs_x"}]))
        self.assertEqual(out.getvalue(), "::add-mask::ghs_x\n")


if __name__ == "__main__":
    unittest.main()
