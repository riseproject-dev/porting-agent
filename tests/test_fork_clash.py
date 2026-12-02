# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""A fork that clashes with the approved upstream is reported to a human with
what it is: the outcome of the pass, the event, and the status entry.

The live case is ``example-org--widget/6``: ``riseproject-upstreaming/widget`` is
a fork of ``sample-dev/widget`` (``sample-dev--widget/3``), not of the upstream
(``tests/fixtures/live-widget-fork-clash``, as committed)."""

from __future__ import annotations

import copy
import json
import unittest
from datetime import datetime
from pathlib import Path

import capacity
import comment_links
import controller
import engine
import provisioning
import reconcile
import schemas
import status_ledger
from tests.helpers import policy

DIRECTORY = Path(__file__).parent / "fixtures" / "live-widget-fork-clash"
FORK = "riseproject-upstreaming/widget"
UP = "example-org/widget"
UP_ID = 483227586
OTHER_ID = 1468806020
NOW = "2026-11-30T12:23:30+00:00"
RUN = "https://github.com/riseproject-dev/porting-agent/actions/runs/1"


def load(name: str) -> dict:
    return json.loads((DIRECTORY / name).read_text())


def plan(**kwargs) -> dict:
    return {"fork": FORK, "upstream_id": UP_ID, "network_id": UP_ID, "fork_id": None} | kwargs


def repo(full: str, ident: int) -> dict:
    return {"id": ident, "full_name": full}


def read(**kwargs) -> dict:
    """The repository at the fork's name, as the API returns it."""
    return {"id": 1469259163, "full_name": FORK, "fork": True, "archived": False,
            "parent": repo("sample-dev/widget", OTHER_ID), "source": repo(UP, UP_ID)} | kwargs


CASES = {
    "not_a_fork": read(fork=False, parent=None, source=None),
    "same_network": read(),
    "other_network": read(parent=repo("someone/widget", 7), source=repo("origin/widget", 5)),
    "archived": read(parent=repo(UP, UP_ID), source=None, archived=True),
    "id_changed": read(parent=repo(UP, UP_ID), source=None),
}


def failure(fork: dict, **kwargs) -> provisioning.ProvisionError:
    try:
        provisioning.check_fork(fork, plan(**kwargs))
    except provisioning.ProvisionError as error:
        return error
    raise AssertionError("the fork was accepted")


class TestOutcome(unittest.TestCase):
    PLAN = {"contribution_id": "example-org--widget/6", "revision": 2, "base_sha": "7" * 40}

    def clash(self, case: str) -> dict:
        error = failure(CASES[case], **({"fork_id": 99} if case == "id_changed" else {}))
        self.assertEqual(error.failure, "fork_mismatch")
        out = provisioning.failure_outcome(self.PLAN, error)
        self.assertEqual((out["status"], out["failure"]), ("failed", "fork_mismatch"))
        self.assertEqual({k: out[k] for k in self.PLAN}, self.PLAN)
        return out["clash"]

    def test_each_case_names_the_fork_its_parent_and_its_network_root(self):
        self.assertEqual(self.clash("not_a_fork"), {"case": "not_a_fork", "fork": FORK})
        self.assertEqual(self.clash("same_network"),
                         {"case": "same_network", "fork": FORK, "parent": "sample-dev/widget", "source": UP})
        self.assertEqual(self.clash("other_network"),
                         {"case": "other_network", "fork": FORK, "parent": "someone/widget",
                          "source": "origin/widget"})
        self.assertEqual(self.clash("archived"), {"case": "archived", "fork": FORK, "parent": UP})
        self.assertEqual(self.clash("id_changed"), {"case": "id_changed", "fork": FORK, "parent": UP})

    def test_a_parent_in_the_upstreams_own_network_is_the_same_network(self):
        # The upstream is itself a fork: its network root is not its own id.
        fork = read(parent=repo("sample-dev/widget", OTHER_ID), source=repo("root/widget", 5))
        self.assertEqual(failure(fork, network_id=5).clash["case"], "same_network")
        self.assertEqual(failure(fork).clash["case"], "other_network")
        # A fork of the same network is never shared: it stops for a human.
        self.assertEqual(failure(read()).clash["case"], "same_network")

    def test_the_approved_fork_is_accepted(self):
        provisioning.check_fork(read(parent=repo(UP, UP_ID)), plan(fork_id=1469259163))

    def test_the_clash_is_bounded_and_redacted(self):
        fork = read(parent=repo("x" * 300 + "/widget", 1), source=repo("ghp_" + "a" * 36 + " /widget", 2))
        self.assertEqual(provisioning.clean_clash(failure(fork).clash),
                         {"case": "other_network", "fork": FORK})
        self.assertIsNone(provisioning.clean_clash({"case": "same_network", "fork": "not a name"}))
        self.assertIsNone(provisioning.clean_clash({"case": "invented", "fork": FORK}))
        self.assertEqual(provisioning.clean_clash({"case": "archived", "fork": FORK, "used_by": "a\nb/1"}),
                         {"case": "archived", "fork": FORK})
        self.assertLessEqual(len(provisioning.clash_why(
            {"case": "same_network", "fork": FORK, "parent": "p/" + "q" * 98, "used_by": "c/1"})), 300)

    def test_other_failures_carry_no_clash(self):
        out = provisioning.failure_outcome(
            self.PLAN, provisioning.ProvisionError("x", failure="branch_conflict"))
        self.assertNotIn("clash", out)
        # A clash is carried only with the code it belongs to.
        error = provisioning.ProvisionError("x", failure="settings",
                                            clash={"case": "archived", "fork": FORK})
        self.assertNotIn("clash", provisioning.failure_outcome(self.PLAN, error))

    def test_the_fork_user_is_the_record_that_names_the_fork(self):
        used = load("sample-dev--widget--3.json")
        rec = load("example-org--widget--6.json")
        self.assertEqual(provisioning.fork_user(FORK.upper(), rec["contribution_id"], [rec, used], []),
                         "sample-dev--widget/3")
        self.assertIsNone(provisioning.fork_user(FORK, used["contribution_id"], [rec, used], []))
        # A record written before forks were recorded: the confirmed
        # provisioning of the fork names its contribution.
        op = load("op-8808c6cf242319067b0e3ce0.json")
        confirmed = dict(op, status="confirmed", contribution_id="sample-dev--widget/3")
        self.assertEqual(provisioning.fork_user(FORK, rec["contribution_id"], [rec], [confirmed]),
                         "sample-dev--widget/3")
        self.assertIsNone(provisioning.fork_user(FORK, rec["contribution_id"], [rec], [op]))


def live_record() -> dict:
    """The live record as committed (in the wait of the retired provisioning
    phase), read as the pipeline reads it now."""
    return engine.with_defaults(load("example-org--widget--6.json"))[0]


def world(case: str, *, other: bool = True):
    """The live record before the outcome of its pass: `queued.provisioning`;
    and the record of the contribution that holds the fork."""
    rec, used = live_record(), load("sample-dev--widget--3.json")
    rec.update(activity="provisioning", pending_human_action=None)
    error = failure(CASES[case], **({"fork_id": 99} if case == "id_changed" else {}))
    out = provisioning.failure_outcome(
        {"contribution_id": rec["contribution_id"], "revision": rec["revision"],
         "base_sha": rec["upstream"]["base_sha"]}, error)
    records = {"a": rec} | ({"b": used} if other else {})
    snap = reconcile.Snapshot(records, {}, {}, {}, {})
    result = reconcile.tick(object(), snap, policy=policy(read_only=False),
                            now=datetime.fromisoformat(NOW), publications=[],
                            pressure=capacity.Pressure(ok=True), provision=out, observe=False)
    staged = {}
    for kind, item in result.staged:
        staged[kind] = item
    return result, staged


def render(staged: dict) -> str:
    return status_ledger.render(staged["events"], staged["contributions"], RUN)


def visible(text: str) -> str:
    return text.split("<details>")[0]


class TestFolded(unittest.TestCase):
    def test_the_committed_record_moves_to_the_wait_before_planning(self):
        rec, added, removed = engine.with_defaults(load("example-org--widget--6.json"))
        schemas.validate("contribution", rec)
        self.assertEqual(engine.state_key(rec), "queued.waiting_human")
        self.assertEqual((rec["pending_human_action"]["kind"], rec["pending_human_action"]["counter"]),
                         ("provisioning_failed", None))
        self.assertEqual((rec["plan_evidence_id"], rec["scope_paths"], rec["fork"]),
                         (None, None, None))
        self.assertIn("state provisioning.waiting_human", removed)
        self.assertIn("state queued.waiting_human", added)
        self.assertEqual(engine.with_defaults(rec), (rec, [], []))

    def test_the_live_case_reaches_the_event_and_the_entry(self):
        result, staged = world("same_network")
        event = staged["events"]
        self.assertNotIn("operations", staged)
        self.assertEqual(event["kind"], "require_provisioning_intervention")
        self.assertEqual(engine.state_key(staged["contributions"]), "queued.waiting_human")
        clash = {"case": "same_network", "fork": FORK, "parent": "sample-dev/widget", "source": UP,
                 "used_by": "sample-dev--widget/3"}
        self.assertEqual(event["details"]["clash"], clash)
        self.assertEqual(event["details"]["why"],
                         f"{FORK} is a fork of sample-dev/widget, in the fork network of {UP}; "
                         "used by sample-dev--widget/3")
        self.assertEqual(result.report["provisioning"],
                         [{"contribution": "example-org--widget/6", "status": "failed",
                           "failure": "fork_mismatch", "folded": True}])
        text = visible(render(staged))
        self.assertEqual(text.split("\n")[0],
                         f"The fork `{FORK}` already belongs to another contribution.")
        self.assertIn("**Your action:**", text)
        self.assertIn("[`sample-dev/widget`](https://github.com/sample-dev/widget)", text)
        self.assertIn(f"[`{UP}`](https://github.com/{UP})", text)
        self.assertIn("GitHub allows only one fork per network in the organization", text)
        self.assertIn("sample-dev--widget/3", text)
        self.assertIn("Decide which contribution keeps the fork", text)
        self.assertIn("`/upstreaming resume", text)
        self.assertIn("`/upstreaming park", text)
        self.assertEqual(len([x for x in text.split("\n") if x.startswith("- ")]), 2)
        self.assertEqual(comment_links.linkify(text), text)
        self.assertIn("Observed:", render(staged))

    def test_the_reminder_keeps_the_short_entry_of_the_wait(self):
        # No operation holds the clash any more: only the event of the wait
        # names it, and the reminder repeats the pending action.
        _, staged = world("same_network")
        rec = staged["contributions"]
        details = controller.reminder_details(rec, {})
        self.assertEqual(details["pending_human_action"], "provisioning_failed")
        self.assertNotIn("clash", details)
        text = visible(status_ledger.render(
            dict(staged["events"], kind="record_reminder", details=details), rec, RUN))
        self.assertTrue(text.startswith("Reminder: setting up the fork failed."), text)
        self.assertIn("**Your action:** Read the `Controller` run", text)
        self.assertNotIn("sample-dev", text)

    def test_each_case_has_its_entry(self):
        expected = {
            "not_a_fork": ("already exists and is not a fork", "never replaces a repository"),
            "same_network": ("already exists for another repository of the same fork network",
                             "in the same fork network as"),
            "other_network": ("belongs to an unrelated fork network", "not of"),
            "archived": ("is archived", "never unarchives"),
            "id_changed": ("is not the repository the pipeline recorded", "repository ID changed"),
        }
        for case, (headline, bullet) in expected.items():
            with self.subTest(case=case):
                _, staged = world(case, other=False)
                self.assertEqual(staged["events"]["details"]["clash"]["case"], case)
                self.assertNotIn("used_by", staged["events"]["details"]["clash"])
                text = visible(render(staged))
                self.assertIn(headline, text.split("\n")[0])
                self.assertIn(bullet, text)
                self.assertIn("**Your action:**", text)
                self.assertLessEqual(len([x for x in text.split("\n") if x.startswith("- ")]), 2)
                self.assertEqual(comment_links.linkify(text), text)
                self.assertNotRegex(text, r"(?<!\()https?://")

    def test_a_clash_the_outcome_does_not_name_keeps_the_generic_entry(self):
        _, staged = world("same_network")
        event = copy.deepcopy(staged["events"])
        event["details"].pop("clash")
        text = visible(status_ledger.render(event, staged["contributions"], RUN))
        self.assertTrue(text.startswith("Setting up the fork failed."))


if __name__ == "__main__":
    unittest.main()
