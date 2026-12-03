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

import app_token
import capacity
import collect
import effects
import provisioning
import reconcile
import status_ledger
from common import CONTROL_REPO, FORK_ORG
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

    def __init__(self, api, *records, policy_=OPEN, mint=None):
        self.mints, self.tokens = [], []

        def default_mint(permissions, repositories):
            self.mints.append((permissions, repositories))
            return f"token-{len(self.mints)}"

        def writer(token):
            self.tokens.append(token)
            return api

        with mock.patch.object(provisioning, "WriteApi", writer), \
                mock.patch.dict(os.environ, {"GITHUB_RUN_ID": "77"}):
            self.outcome = provisioning.run(api, records, policy_, mint or default_mint)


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
              "administration": "write"}, ["proj"])])
        self.assertEqual(done.tokens, ["token-1", "token-2"])
        self.assertEqual(api.writes[0][1], f"/repos/{UP}/forks")
        self.assertEqual(api.head, SHA_C)

    def test_an_existing_fork_is_reused_without_the_creation_token(self):
        api = Api()
        done = Pass(api, request())
        self.assertEqual(done.outcome["status"], "provisioned")
        self.assertEqual([repositories for _p, repositories in done.mints], [["proj"]])
        self.assertFalse(any(p.endswith("/forks") for _m, p, _b in api.writes))

    def test_one_request_a_pass_the_least_failed_first(self):
        failing = request(contribution_id="a--a/1")
        failing["budget"] = dict(failing["budget"], github_failures=dict(
            failing["budget"]["github_failures"], count=2))
        done = Pass(Api(), failing, request())
        self.assertEqual(done.outcome["contribution_id"], request()["contribution_id"])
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
        snap = reconcile.Snapshot({"c": rec}, {}, {}, {})
        result = reconcile.tick(api, snap, policy=OPEN, now=datetime.fromisoformat(NOW),
                                publications=[], pressure=capacity.Pressure(ok=True),
                                provision=done.outcome, observe=False)
        event = [r for k, r in result.staged if k == "events"][0]
        self.assertEqual((event["kind"], event["details"]["replaced_head"],
                          event["details"]["head"]), ("provision_fork", SHA_B, SHA_C))
        final = [r for k, r in result.staged if k == "contributions"][-1]
        self.assertEqual((final["phase"], final["fork"]["head_sha"]), ("planning", SHA_C))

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
        snap = reconcile.Snapshot({"c": rec}, {}, {}, {})
        result = reconcile.tick(api, snap, policy=OPEN, now=datetime.fromisoformat(NOW),
                                publications=[], pressure=capacity.Pressure(ok=True),
                                provision=outcome, observe=False)
        self.assertEqual([r["kind"] for k, r in result.staged if k == "events"][0], "provision_fork")
        final = [r for k, r in result.staged if k == "contributions"][-1]
        self.assertEqual((final["phase"], final["fork"]["name"], final["fork"]["head_sha"]),
                         ("planning", FORK, SHA_C))


class TestReconcilerPass(unittest.TestCase):
    """``reconcile.provisioning_pass``: where the pass runs and with what."""

    def run_pass(self, env, records=None, **patches):
        snap = reconcile.Snapshot({"c": request()} if records is None else records, {}, {}, {})
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.multiple(provisioning, **patches) if patches else mock.patch.dict({}):
            out = reconcile.provisioning_pass(snap, OPEN, reconcile.fork_minter())
            return out, dict(os.environ)

    def test_only_a_trusted_run_on_main_writes_to_a_fork(self):
        for name, value in (("GITHUB_ACTIONS", "false"), ("GITHUB_REPOSITORY", "someone/fork"),
                            ("GITHUB_REF", "refs/heads/feature"), ("GITHUB_REF", None)):
            env = dict(TRUSTED, **APP, **{name: value})
            if value is None:
                del env[name]
            with self.subTest(name=name, value=value), \
                    mock.patch.object(collect, "Api", self.fail), \
                    mock.patch.object(app_token, "mint", self.fail):
                out, left = self.run_pass(env, run=self.fail)
            self.assertIsNone(out)
            # The App's key leaves the environment in every case.
            self.assertFalse(set(APP) & set(left))

    def test_the_tokens_are_minted_from_the_fork_organization_app_only(self):
        api = Api(exists=False)
        mints = []

        def mint(client_id, private_key, owner, *, permissions, repositories=None):
            mints.append((client_id, private_key, owner, repositories))
            return "minted"

        tokens = []
        with mock.patch.object(collect, "Api", lambda **kwargs: api), \
                mock.patch.object(app_token, "mint", mint):
            out, left = self.run_pass(dict(TRUSTED, **APP, **OTHER_TOKENS),
                                      WriteApi=lambda token: tokens.append(token) or api)
        self.assertEqual(out["status"], "provisioned")
        self.assertEqual(mints, [("client", "key", FORK_ORG, None),
                                 ("client", "key", FORK_ORG, ["proj"])])
        self.assertEqual(tokens, ["minted", "minted"])
        self.assertFalse(set(APP) & set(left))

    def test_missing_credentials_fail_the_run_and_no_other_token_is_used(self):
        api = Api()
        with mock.patch.object(collect, "Api", lambda **kwargs: api), \
                self.assertRaisesRegex(app_token.MintError, "not set"):
            self.run_pass(dict(TRUSTED, **OTHER_TOKENS), WriteApi=self.fail)
        self.assertEqual(api.writes, [])

    def test_only_a_trusted_run_on_main_makes_an_effect(self):
        snap = reconcile.Snapshot({"c": request()}, {}, {}, {})
        now = datetime.fromisoformat(NOW)
        for name, value in (("GITHUB_ACTIONS", "false"), ("GITHUB_REPOSITORY", "someone/fork"),
                            ("GITHUB_REF", "refs/heads/feature"), ("GITHUB_REF", None)):
            env = dict(TRUSTED, **{name: value})
            if value is None:
                del env[name]
            with self.subTest(name=name, value=value), \
                    mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch.object(collect, "Api", self.fail), \
                    mock.patch.object(effects, "run", self.fail):
                self.assertEqual(reconcile.effects_pass(snap, OPEN, self.fail, "issue", now), {})

    def test_the_effects_pass_gets_the_minter_and_the_issue_token_it_is_given(self):
        snap = reconcile.Snapshot({"c": request()}, {}, {}, {"e": {"evidence_id": "e"}})
        now = datetime.fromisoformat(NOW)
        calls = []

        def run(reader, records, evidence, policy_, mint, *, now, issue_api):
            calls.append((reader, records, evidence, policy_, mint, now, issue_api))
            return {"c": {"effect": "none"}}

        def mint(permissions, repositories):
            self.fail("the pass itself mints nothing")

        for issue_token in ("issue", ""):
            with self.subTest(issue_token=issue_token), \
                    mock.patch.dict(os.environ, dict(TRUSTED, **OTHER_TOKENS), clear=True), \
                    mock.patch.object(collect, "Api", lambda **kwargs: "reader"), \
                    mock.patch.object(status_ledger, "Api", lambda token: ("issues", token)), \
                    mock.patch.object(effects, "run", run):
                out = reconcile.effects_pass(snap, OPEN, mint, issue_token, now)
            self.assertEqual(out, {"c": {"effect": "none"}})
            reader, records, evidence, policy_, minter, at, issue_api = calls.pop()
            self.assertEqual((reader, records, evidence, policy_, at),
                             ("reader", list(snap.contributions.values()), snap.evidence, OPEN, now))
            self.assertIs(minter, mint)
            # Without the issue token there is no client for the package
            # comment, and no other token takes its place.
            self.assertEqual(issue_api, ("issues", "issue") if issue_token else None)

    def test_the_reconcile_command_takes_its_credentials_out_of_the_environment(self):
        source = (ROOT / "reconcile.py").read_text()
        command = source[source.index("def cmd_reconcile("):]
        self.assertEqual(command.count("fork_minter()"), 1)
        self.assertEqual(command.count('os.environ.get("GH_TOKEN", "")'), 1)
        self.assertNotIn("UPSTREAMING_ISSUE_TOKEN", source)
        self.assertLess(command.index("fork_minter()"), command.index("provisioning_pass("))
        self.assertLess(command.index("provisioning_pass("), command.index("effects_pass("))
        for token in ("GITHUB_TOKEN", "GH_TOKEN", "github.token"):
            self.assertNotIn(token, source[source.index("def trusted_run("):
                                           source.index("def cmd_reconcile(")])

    def test_the_pass_reads_no_other_token(self):
        for name in ("provisioning.py", "app_token.py"):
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
