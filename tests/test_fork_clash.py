# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""A fork that clashes with the approved upstream is reported to a human with
what it is: the receipt, the event, the operation, and the status entry.

The live case is ``example-org--widget/6``: ``riseproject-upstreaming/widget`` is
a fork of ``sample-dev/widget`` (``sample-dev--widget/3``), not of the upstream
(``tests/fixtures/live-widget-fork-clash``, as committed). A fork of the same
fork network is now shared, so that case is no clash any more; a receipt of
it from before is still folded and worded."""

from __future__ import annotations

import copy
import json
import unittest
from datetime import datetime
from pathlib import Path

import capacity
import comment_links
import controller
import provisioning
import reconcile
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


SHARED = read()
CASES = {
    "not_a_fork": read(fork=False, parent=None, source=None),
    "same_network": SHARED,
    "other_network": read(parent=repo("someone/widget", 7), source=repo("origin/widget", 5)),
    "archived": read(parent=repo(UP, UP_ID), source=None, archived=True),
    "id_changed": read(parent=repo(UP, UP_ID), source=None),
}


def failure(fork: dict, **kwargs) -> provisioning.ProvisionError:
    if fork is SHARED:
        # The receipt of a same-network fork from before forks were shared.
        return provisioning.ProvisionError(
            "fork identity/network is not the approved upstream", failure="fork_mismatch",
            clash=provisioning.clean_clash({"case": "same_network", "fork": FORK,
                                            "parent": fork["parent"], "source": fork["source"]}))
    try:
        provisioning.check_fork(fork, plan(**kwargs))
    except provisioning.ProvisionError as error:
        return error
    raise AssertionError("the fork was accepted")


class TestReceipt(unittest.TestCase):
    META = {"operation_id": "op-" + "a" * 24, "contribution_id": "example-org--widget/6",
            "revision": 2, "run_id": "46417988748"}

    def clash(self, case: str) -> dict:
        error = failure(CASES[case], **({"fork_id": 99} if case == "id_changed" else {}))
        self.assertEqual(error.failure, "fork_mismatch")
        receipt = provisioning.failure_receipt(self.META, "preflight", error)
        self.assertEqual((receipt["status"], receipt["failure"]), ("failed", "fork_mismatch"))
        return receipt["clash"]

    def test_each_case_names_the_fork_its_parent_and_its_network_root(self):
        self.assertEqual(self.clash("not_a_fork"), {"case": "not_a_fork", "fork": FORK})
        self.assertEqual(self.clash("same_network"),
                         {"case": "same_network", "fork": FORK, "parent": "sample-dev/widget", "source": UP})
        self.assertEqual(self.clash("other_network"),
                         {"case": "other_network", "fork": FORK, "parent": "someone/widget",
                          "source": "origin/widget"})
        self.assertEqual(self.clash("archived"), {"case": "archived", "fork": FORK, "parent": UP})
        self.assertEqual(self.clash("id_changed"), {"case": "id_changed", "fork": FORK, "parent": UP})

    def test_a_fork_of_the_same_network_is_shared(self):
        provisioning.check_fork(SHARED, plan(fork_id=1469259163))
        self.assertTrue(provisioning.shared(SHARED, plan()))
        # The upstream is itself a fork: its network root is not its own id.
        fork = read(parent=repo("sample-dev/widget", OTHER_ID), source=repo("root/widget", 5))
        provisioning.check_fork(fork, plan(network_id=5))
        self.assertEqual(failure(fork).clash["case"], "other_network")
        # An archived fork of the network, or one that is no fork, is never shared.
        self.assertEqual(failure(read(archived=True)).clash["case"], "archived")
        self.assertFalse(provisioning.shared(read(fork=False), plan()))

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
        receipt = provisioning.failure_receipt(
            self.META, "initialize", provisioning.ProvisionError("x", failure="branch_conflict"))
        self.assertNotIn("clash", receipt)


def world(case: str, *, other: bool = True):
    """The live record before its receipt: provisioning, idle, the operation
    planned; and the record of the contribution that holds the fork."""
    rec, op, used = load("example-org--widget--6.json"), load("op-8808c6cf242319067b0e3ce0.json"), \
        load("sample-dev--widget--3.json")
    rec.update(activity="idle", pending_human_action=None, active_operation_id=op["operation_id"])
    op.update(status="planned", external_ids={"launch_attempts": 1})
    error = failure(CASES[case], **({"fork_id": 99} if case == "id_changed" else {}))
    receipt = provisioning.failure_receipt(
        {"operation_id": op["operation_id"], "contribution_id": rec["contribution_id"],
         "revision": rec["revision"], "run_id": "46417988748"}, "preflight", error)
    receipt = dict(receipt, provision_run_id="46417988748", provision_artifact_id=15378072073)
    records = {"a": rec} | ({"b": used} if other else {})
    snap = reconcile.Snapshot(records, {op["operation_id"]: op}, {}, {}, {})
    result = reconcile.tick(object(), snap, policy=policy(read_only=False),
                            now=datetime.fromisoformat(NOW), publications=[],
                            pressure=capacity.Pressure(ok=True), provisions=[receipt], observe=False)
    staged = {}
    for kind, item in result.staged:
        staged[kind] = item
    return result, staged


def render(staged: dict) -> str:
    return status_ledger.render(staged["events"], staged["contributions"], RUN)


def visible(text: str) -> str:
    return text.split("<details>")[0]


class TestFolded(unittest.TestCase):
    def test_the_live_case_reaches_the_event_the_operation_and_the_entry(self):
        result, staged = world("same_network")
        event, op = staged["events"], staged["operations"]
        self.assertEqual(event["kind"], "require_provisioning_intervention")
        clash = {"case": "same_network", "fork": FORK, "parent": "sample-dev/widget", "source": UP,
                 "used_by": "sample-dev--widget/3"}
        self.assertEqual(event["details"]["clash"], clash)
        self.assertEqual(event["details"]["why"],
                         f"{FORK} is a fork of sample-dev/widget, in the fork network of {UP}; "
                         "used by sample-dev--widget/3")
        self.assertEqual(json.loads(op["external_ids"]["provision_clash"]), clash)
        self.assertEqual(result.report["provisions"][0]["why"], event["details"]["why"])
        text = visible(render(staged))
        self.assertEqual(text.split("\n")[0],
                         f"The fork `{FORK}` already belongs to another contribution.")
        self.assertIn("**Your action:**", text)
        self.assertIn("[`sample-dev/widget`](https://github.com/sample-dev/widget)", text)
        self.assertIn(f"[`{UP}`](https://github.com/{UP})", text)
        self.assertIn("GitHub allows only one fork per network in the organization", text)
        self.assertIn("sample-dev--widget/3", text)
        # A receipt of the clash from before forks were shared: the record
        # migration resumes provisioning, nothing is asked of anyone.
        self.assertIn("Nothing to do", text)
        self.assertIn("provisioning restarts by itself", text)
        self.assertEqual(len([x for x in text.split("\n") if x.startswith("- ")]), 2)
        self.assertEqual(comment_links.linkify(text), text)
        self.assertIn("Observed:", render(staged))

    def test_the_reminder_repeats_the_entry_from_the_operation(self):
        _, staged = world("same_network")
        rec, op = staged["contributions"], staged["operations"]
        details = controller.reminder_details(rec, {op["operation_id"]: op})
        self.assertEqual(details["clash"]["used_by"], "sample-dev--widget/3")
        self.assertIn("already belongs to another contribution",
                      visible(status_ledger.render(
                          dict(staged["events"], kind="record_reminder", details=details), rec, RUN)))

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

    def test_a_clash_the_receipt_does_not_name_keeps_the_generic_entry(self):
        _, staged = world("same_network")
        event = copy.deepcopy(staged["events"])
        event["details"].pop("clash")
        text = visible(status_ledger.render(event, staged["contributions"], RUN))
        self.assertTrue(text.startswith("Setting up the fork failed."))


if __name__ == "__main__":
    unittest.main()
