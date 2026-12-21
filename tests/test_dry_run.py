# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""``python -m pipeline tick --dry-run``: every write to GitHub is logged
and not sent (``collect.write``), an effect a dry run stops is reported and
never folded, and no state is written."""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from pipeline import (
    collect,
    effects,
    issue_status,
    provisioning,
    state,
    status_ledger,
    tick,
    tokens,
)
from pipeline.common import CONTROL_REPO, canonical_json
from pipeline.options import TickOptions
from pipeline.steps import launch
from scripts import plan_comment
from tests.helpers import contribution, policy
from tests.test_effects import Reader, unpublished

NOW = datetime(2026, 11, 23, 9, 0, tzinfo=timezone.utc)
APP = {tokens.CLIENT_ID_ENV: "client", tokens.PRIVATE_KEY_ENV: "key"}


def no_network(*_args, **_kwargs):
    raise AssertionError("a dry run sent a request")


class DryRunCase(unittest.TestCase):
    def setUp(self):
        collect.WRITES.clear()
        collect.configure(dry_run=True)
        self.addCleanup(collect.configure)
        self.addCleanup(collect.WRITES.clear)


class TestTheGate(DryRunCase):
    def test_a_write_is_recorded_and_not_sent(self):
        with self.assertLogs("porting.github", "WARNING") as logs, \
                self.assertRaises(collect.DryRun):
            collect.write("POST", "/repos/o/r/issues/1/comments", {"body": "hello"})
        self.assertEqual(collect.WRITES, [{"method": "POST", "target":
                                           "/repos/o/r/issues/1/comments",
                                           "summary": '{"body": "hello"}', "sent": False}])
        self.assertIn("DRY-RUN POST /repos/o/r/issues/1/comments", logs.output[0])

    def test_without_a_dry_run_the_write_is_logged_and_goes_on(self):
        collect.configure()
        collect.write("PATCH", "/repos/o/r/issues/1", {"state": "closed"})
        self.assertTrue(collect.WRITES[-1]["sent"])

    def test_a_long_body_is_summarized(self):
        with self.assertRaises(collect.DryRun):
            collect.write("POST", "/x", {"body": "y" * 1000})
        self.assertLessEqual(len(collect.WRITES[-1]["summary"]), 240)


class TestEveryWriteClientStopsAtTheGate(DryRunCase):
    """No write client sends anything under a dry run."""

    def test_the_clients(self):
        with mock.patch("urllib.request.urlopen", no_network), \
                mock.patch("urllib.request.OpenerDirector.open", no_network):
            calls = {
                "provisioning": lambda: provisioning.WriteApi("t").write(
                    "POST", "/repos/o/r/git/refs", {"ref": "x"}),
                "status ledger": lambda: status_ledger.Api("t").request(
                    "POST", f"/repos/{CONTROL_REPO}/issues/1/comments", {"body": "b"}),
                "issue status": lambda: issue_status.Api("t").request(
                    "PATCH", f"/repos/{CONTROL_REPO}/issues/1", {"labels": []}),
                "project field": lambda: issue_status.Api("t").graphql(
                    "mutation($a: ID!) { x }", {"a": "1"}),
                "plan comment": lambda: plan_comment.request(
                    "POST", f"/repos/{CONTROL_REPO}/issues/1/comments", "t", {"body": "b"}),
                "launch": lambda: launch.dispatch("t", {
                    "workflow": "worker.lock.yml", **{name: "1" for name in launch.INPUTS}}),
            }
            for name, call in calls.items():
                with self.subTest(client=name), self.assertRaises(collect.DryRun):
                    call()
        self.assertEqual(len(collect.WRITES), len(calls))
        self.assertFalse(any(entry["sent"] for entry in collect.WRITES))

    def test_a_read_of_an_issue_client_goes_through_the_cached_reader(self):
        with mock.patch.object(collect.Api, "get", return_value=[{"id": 1}]) as get, \
                mock.patch("urllib.request.urlopen", no_network):
            self.assertEqual(status_ledger.Api("t").request(
                "GET", f"/repos/{CONTROL_REPO}/issues/1/comments"), [{"id": 1}])
        get.assert_called_once_with(f"/repos/{CONTROL_REPO}/issues/1/comments")
        self.assertEqual(collect.WRITES, [])

    def test_the_fork_token_is_not_minted(self):
        with mock.patch.dict(os.environ, APP), \
                mock.patch("pipeline.app_token.mint", side_effect=AssertionError("minted")):
            mint = tokens.fork_minter()
            with self.assertRaises(collect.DryRun):
                mint(effects.FORK_PERMISSIONS, ["proj"])
        self.assertEqual(collect.WRITES[0]["method"], "MINT")


class TestEffectsUnderADryRun(DryRunCase):
    def test_a_due_effect_is_a_dry_run_outcome(self):
        rec = unpublished()
        with mock.patch.dict(os.environ, APP), \
                mock.patch("pipeline.app_token.mint", side_effect=AssertionError("minted")):
            out = effects.run(Reader(), [rec], {}, policy(), tokens.fork_minter(), now=NOW)
        outcome = out[rec["contribution_id"]]
        self.assertEqual((outcome["effect"], outcome["status"]),
                         (effects.DEVELOPMENT_PR, effects.DRY_RUN))
        self.assertNotIn("wrote", outcome)


class TestTheTick(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(collect.configure)
        self.root = Path(self.tmp.name)
        self.record = contribution(activity="fix_needed", plan_evidence_id="plan-1",
                                   scope_paths=["a"], scope_coverage_complete=True)
        path = self.root / state.record_path("contributions", self.record)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(canonical_json(self.record))

    def files(self):
        return {p.relative_to(self.root).as_posix(): p.read_text()
                for p in sorted(self.root.rglob("*.json")) if p.name != "report.json"}

    def run_tick(self, **options):
        report = self.root / "report.json"
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(io.StringIO()), \
                mock.patch("pipeline.tick.load_policy", return_value=policy()):
            code = tick.run(TickOptions(root=str(self.root), report=str(report), offline=True,
                                        **options))
        return code, json.loads(report.read_text())

    def test_a_dry_run_writes_no_state_and_names_what_it_would_write(self):
        before = self.files()
        code, report = self.run_tick(dry_run=True)
        self.assertEqual(code, 0)
        self.assertEqual(self.files(), before)
        self.assertTrue(report["dry_run"])
        self.assertEqual(report["written"], [])
        self.assertTrue(report["would_write"])
        # The same tick without the dry run writes exactly those files.
        code, real = self.run_tick()
        self.assertFalse(real["dry_run"])
        self.assertEqual(real["written"], report["would_write"])

    def test_a_read_only_policy_is_a_dry_run(self):
        before = self.files()
        with mock.patch("pipeline.tick.load_policy",
                        return_value=dict(policy(), read_only=True)):
            with contextlib.redirect_stderr(io.StringIO()), \
                    contextlib.redirect_stdout(io.StringIO()):
                code = tick.run(TickOptions(root=str(self.root), offline=True,
                                            report=str(self.root / "report.json")))
        self.assertEqual(code, 0)
        self.assertEqual(self.files(), before)

    def test_the_tick_needs_the_control_token_to_read(self):
        stderr = io.StringIO()
        with mock.patch.dict(os.environ, {}, clear=True), contextlib.redirect_stderr(stderr), \
                mock.patch("pipeline.tick.load_policy", return_value=policy()):
            self.assertEqual(tick.run(TickOptions(root=str(self.root), dry_run=True)), 1)
        self.assertIn("GH_TOKEN is required", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
