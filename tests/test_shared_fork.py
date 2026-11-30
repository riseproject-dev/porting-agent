# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""A fork is shared by the contributions of its fork network: provisioning
accepts a fork of another repository of the network and writes only the
contribution's own branch.

The live case is ``example-org--widget/6``: ``riseproject-upstreaming/widget`` is a
fork of ``sample-dev/widget`` (``sample-dev--widget/3``, on ``riscv64-dev`` and
``riscv64``), in the fork network of ``example-org/widget``
(``tests/fixtures/live-widget-fork-clash``, as committed)."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

import branches
import collect
import engine
import provisioning
import reconcile
import recovery
from tests.helpers import NOW, SHA_A, SHA_B, SHA_C, policy

LIVE = Path(__file__).parent / "fixtures" / "live-widget-fork-clash"
FORK = "riseproject-upstreaming/widget"
UP = "example-org/widget"
UP_ID = 483227586
OTHER_ID = 1468806020
FORK_ID = 1469259163


def load(name: str) -> dict:
    return json.loads((LIVE / name).read_text())


class ProvisionApi:
    """A shared fork: a fork of sample-dev/widget, whose network root is the
    upstream, with the branches of sample-dev--widget/3 on it."""

    SAFE = "permissions: {contents: read}\njobs: {}\n"
    UNSAFE = "permissions: {contents: write}\non: push\njobs: {}\n"

    def __init__(self, fork=None, workflows=None, state="active"):
        self.writes = []
        self.branches = {"main": SHA_C, "riscv64-dev": SHA_A, "riscv64": SHA_B}
        # The text of `ci.yml` by branch (or commit); every other branch
        # that exists holds the safe one.
        self.workflows = dict(workflows or {})
        self.state = state
        self.fork = fork or {"id": FORK_ID, "full_name": FORK, "fork": True, "archived": False,
                             "default_branch": "main", "parent": {"id": OTHER_ID, "full_name": "sample-dev/widget"},
                             "source": {"id": UP_ID, "full_name": UP}}

    def get(self, path):
        if path == f"/repos/{UP}":
            return {"id": UP_ID, "full_name": UP, "default_branch": "main"}
        if path == f"/repos/{UP}/git/commits/{SHA_C}":
            return {"sha": SHA_C}
        if path == f"/repos/{FORK}":
            return self.fork
        if path.startswith(f"/repos/{FORK}/branches/"):
            name = path.rsplit("/", 1)[1]
            if name not in self.branches:
                raise collect.CollectError("HTTP 404")
            return {"name": name, "commit": {"sha": self.branches[name],
                                             "commit": {"tree": {"sha": "d" * 40}}, "parents": []}}
        if path == f"/repos/{FORK}/actions/permissions/workflow":
            return {"default_workflow_permissions": "read", "can_approve_pull_request_reviews": False}
        if path == f"/repos/{FORK}/actions/permissions":
            return {"enabled": True, "allowed_actions": "all"}
        if path == f"/repos/{FORK}/actions/workflows?per_page=100":
            return {"total_count": 1, "workflows": [{"path": ".github/workflows/ci.yml",
                                                     "state": self.state}]}
        if path.startswith(f"/repos/{FORK}/contents/"):
            import base64
            ref = path.rsplit("?ref=", 1)[1]
            if ref not in self.branches and ref not in self.workflows \
                    and not (len(ref) == 40 and set(ref) <= set("0123456789abcdef")):
                raise collect.CollectError("HTTP 404")
            if path.startswith(f"/repos/{FORK}/contents/.github/workflows?"):
                return [{"type": "file", "name": "ci.yml", "path": ".github/workflows/ci.yml"}]
            text = self.workflows.get(ref, self.SAFE)
            return {"type": "file", "encoding": "base64", "content": base64.b64encode(text.encode()).decode()}
        raise AssertionError(path)

    def write(self, method, path, body):
        self.writes.append((method, path, body))
        if path == f"/repos/{FORK}/git/refs":
            self.branches[body["ref"].removeprefix("refs/heads/")] = body["sha"]
        if path.endswith("/disable"):
            self.state = "disabled_manually"
        if path.endswith("/enable"):
            self.state = "active"
        return {}


def live_request(ref="riscv64-example-org-dev"):
    rec = load("example-org--widget--6.json")
    rec.update(activity="idle", pending_human_action=None)
    op = recovery.plan(contribution_id=rec["contribution_id"], revision=rec["revision"],
                       kind="fork_provision", policy_version="test", reason_ids=[rec["plan_evidence_id"]],
                       target={"repository": FORK, "repository_id": None, "ref": ref,
                               "base_sha": rec["upstream"]["base_sha"], "expected_head": None},
                       proposed={"commit": rec["upstream"]["base_sha"], "marker": "provision"}, now=NOW)
    rec["active_operation_id"] = op["operation_id"]
    rec["upstream"]["base_sha"] = SHA_C
    op["target"]["base_sha"] = SHA_C
    return rec, op


class TestProvisioningOnASharedFork(unittest.TestCase):
    def test_the_fork_of_the_network_is_shared_and_only_the_own_branch_is_written(self):
        rec, op = live_request()
        api = ProvisionApi()
        plan = provisioning.preflight(api, rec, op, policy(read_only=False))
        self.assertEqual((plan["create"], plan["shared"], plan["dev_ref"]),
                         (False, True, "riscv64-example-org-dev"))
        plan = provisioning.create_or_reuse(api, None, plan)
        out = provisioning.initialize(api, dict(plan, created=False))
        self.assertEqual(out["head_sha"], SHA_C)
        self.assertEqual(api.writes, [
            ("POST", f"/repos/{FORK}/git/refs", {"ref": "refs/heads/riscv64-example-org-base", "sha": SHA_C}),
            ("POST", f"/repos/{FORK}/git/refs", {"ref": "refs/heads/riscv64-example-org-dev", "sha": SHA_C})])
        # The branches of the other contribution and the default branch are as they were.
        self.assertEqual({k: v for k, v in api.branches.items()
                          if k not in ("riscv64-example-org-dev", "riscv64-example-org-base")},
                         {"main": SHA_C, "riscv64-dev": SHA_A, "riscv64": SHA_B})

    def test_a_second_run_writes_nothing(self):
        rec, op = live_request()
        api = ProvisionApi()
        api.branches["riscv64-example-org-dev"] = SHA_C
        api.branches["riscv64-example-org-base"] = SHA_C
        plan = provisioning.preflight(api, rec, op, policy(read_only=False))
        provisioning.initialize(api, dict(plan, created=False))
        self.assertEqual(api.writes, [])

    def test_the_legacy_branch_is_refused_for_a_new_contribution(self):
        rec, op = live_request("riscv64-dev")
        with self.assertRaises(provisioning.ProvisionRefused):
            provisioning.validate_request(rec, op, policy(read_only=False))

    def test_an_unrelated_network_still_stops(self):
        rec, op = live_request()
        api = ProvisionApi(fork={"id": FORK_ID, "full_name": FORK, "fork": True, "archived": False,
                                 "default_branch": "main", "parent": {"id": 7, "full_name": "x/widget"},
                                 "source": {"id": 5, "full_name": "root/widget"}})
        with self.assertRaises(provisioning.ProvisionError) as caught:
            provisioning.preflight(api, rec, op, policy(read_only=False))
        self.assertEqual((caught.exception.failure, caught.exception.clash["case"]),
                         ("fork_mismatch", "other_network"))
        for fork, case in ((dict(api.fork, fork=False, parent=None, source=None), "not_a_fork"),
                           (dict(ProvisionApi().fork, archived=True), "archived")):
            api.fork = fork
            with self.assertRaises(provisioning.ProvisionError) as caught:
                provisioning.preflight(api, rec, op, policy(read_only=False))
            self.assertEqual(caught.exception.clash["case"], case)

    def test_the_receipt_records_the_three_branches(self):
        rec, op = live_request()
        used = load("sample-dev--widget--3.json")
        used = engine.with_defaults(used)[0]
        api = ProvisionApi()
        receipt = {"status": "provisioned", "operation_id": op["operation_id"],
                   "contribution_id": rec["contribution_id"], "revision": rec["revision"],
                   "fork": FORK, "fork_id": FORK_ID, "upstream_id": UP_ID, "base_sha": SHA_C,
                   "head_sha": SHA_C, "actions_read_only": True, "dev_ref": "riscv64-example-org-dev",
                   "provision_run_id": "1"}
        api.branches["riscv64-example-org-dev"] = SHA_C
        snap = reconcile.Snapshot({"a": rec, "b": used}, {op["operation_id"]: op}, {}, {}, {})

        def fold(snap):
            contributions = dict(snap.contributions)
            report = reconcile.fold_provisioning_receipts(
                ReadApi(api), [receipt], contributions,
                {"example-org--widget/6": "a", "sample-dev--widget/3": "b"}, snap, reconcile.TickOutput(),
                policy=policy(read_only=False), now=NOW, skip=frozenset())
            return report, contributions
        # The base branch is read back at the frozen base before anything
        # is recorded.
        report, _ = fold(snap)
        self.assertEqual(report[0]["status"], "fork identity/ref mismatch")
        api.branches["riscv64-example-org-base"] = SHA_A
        self.assertEqual(fold(snap)[0][0]["status"], "fork identity/ref mismatch")
        api.branches["riscv64-example-org-base"] = SHA_C
        report, contributions = fold(snap)
        self.assertEqual(report, [{"contribution": "example-org--widget/6", "status": "provisioned"}])
        fork = contributions["a"]["fork"]
        self.assertEqual((fork["head_ref"], fork["upstream_ref"], fork["base_ref"], fork["name"]),
                         ("riscv64-example-org-dev", "riscv64-example-org", "riscv64-example-org-base",
                          FORK))
        self.assertEqual(engine.state_key(contributions["a"]), "development.fix_needed")
        # A name the other contribution of the fork holds is never recorded.
        rec2, op2 = live_request("riscv64-example-org-6-dev")
        snap = reconcile.Snapshot({"a": rec2, "b": dict(used, fork=dict(
            used["fork"], head_ref="riscv64-example-org-6-dev", upstream_ref="riscv64-example-org-6"))},
            {op2["operation_id"]: op2}, {}, {}, {})
        api.branches["riscv64-example-org-6-dev"] = SHA_C
        api.branches["riscv64-example-org-6-base"] = SHA_C
        contributions = dict(snap.contributions)
        report = reconcile.fold_provisioning_receipts(
            ReadApi(api), [dict(receipt, operation_id=op2["operation_id"], dev_ref=None) | {
                "dev_ref": "riscv64-example-org-6-dev"}], contributions,
            {"example-org--widget/6": "a", "sample-dev--widget/3": "b"}, snap, reconcile.TickOutput(),
            policy=policy(read_only=False), now=NOW, skip=frozenset())
        self.assertEqual(report[0]["status"], "fork identity/ref mismatch")


class TestWorkflowsOfASharedFork(unittest.TestCase):
    """A workflow runs or not for the whole fork, by path: it is enabled only
    when it is safe on every branch of the fork's contributions."""

    A = ("riscv64-dev", "riscv64", "main")
    B = ("riscv64-example-org-dev", "riscv64-example-org", "riscv64-example-org-base")

    def api(self, unsafe_on=None, state="active"):
        api = ProvisionApi(workflows={unsafe_on: ProvisionApi.UNSAFE} if unsafe_on else {},
                           state=state)
        api.branches.update({name: SHA_C for name in self.B})
        return api

    def test_a_safe_copy_never_enables_an_unsafe_one(self):
        # Contribution A's copy of the workflow is safe, contribution B's
        # development branch makes it unsafe: it is disabled for the fork.
        api = self.api(unsafe_on="riscv64-example-org-dev")
        out = provisioning.configure_inherited_workflows(api, FORK, "riscv64-dev",
                                                         ["main", *self.A, *self.B])
        self.assertEqual(out, {"enabled": [], "disabled": [".github/workflows/ci.yml"]})
        self.assertEqual(api.writes, [("PUT", f"/repos/{FORK}/actions/workflows/ci.yml/disable", {})])
        # A disabled one is not enabled by a later decision from A's branch.
        api.writes.clear()
        out = provisioning.configure_inherited_workflows(api, FORK, "riscv64-dev",
                                                         ["main", *self.A, *self.B])
        self.assertEqual((out["enabled"], api.writes), ([], []))

    def test_the_decision_is_the_same_from_either_branch(self):
        for primary in ("riscv64-dev", "riscv64-example-org-dev", "main"):
            for unsafe in ("riscv64-dev", "riscv64-example-org-dev", "riscv64-example-org-base",
                           "main"):
                with self.subTest(primary=primary, unsafe=unsafe):
                    api = self.api(unsafe_on=unsafe, state="disabled_manually")
                    out = provisioning.configure_inherited_workflows(
                        api, FORK, primary, ["main", *self.A, *self.B])
                    self.assertEqual(out["enabled"], [])
                    self.assertEqual(api.writes, [])

    def test_safe_everywhere_is_enabled(self):
        api = self.api(state="disabled_manually")
        out = provisioning.configure_inherited_workflows(api, FORK, "riscv64-example-org-dev",
                                                         ["main", *self.A, *self.B])
        self.assertEqual(out["enabled"], [".github/workflows/ci.yml"])

    def test_a_branch_that_does_not_exist_yet_is_skipped(self):
        api = self.api(state="disabled_manually")
        out = provisioning.configure_inherited_workflows(api, FORK, "main", ["riscv64-nowhere-dev"])
        self.assertEqual(out["enabled"], [".github/workflows/ci.yml"])
        # The branch the decision is made from must exist.
        with self.assertRaises(collect.CollectError):
            provisioning.configure_inherited_workflows(api, FORK, "riscv64-nowhere-dev", ["main"])

    def test_provisioning_reads_every_branch_of_the_fork(self):
        """Provisioning of B on A's fork: A's upstream branch is unsafe, so the
        workflow is disabled although B's own copy is safe."""
        rec, op = live_request()
        api = self.api(unsafe_on="riscv64")
        for name in self.B:
            api.branches.pop(name)
        plan = provisioning.preflight(api, rec, op, policy(read_only=False))
        records = [engine.with_defaults(load("sample-dev--widget--3.json"))[0]]
        plan["fork_refs"] = sorted(branches.fork_branches(FORK, records))
        self.assertEqual(plan["fork_refs"], ["main", "riscv64", "riscv64-dev"])
        out = provisioning.initialize(api, dict(plan, created=False))
        self.assertEqual(out["disabled_workflows"], [".github/workflows/ci.yml"])
        self.assertIn(("PUT", f"/repos/{FORK}/actions/workflows/ci.yml/disable", {}), api.writes)
        # The new branches are read at the frozen base before they exist.
        api2 = self.api(unsafe_on=SHA_C)
        for name in self.B:
            api2.branches.pop(name)
        out = provisioning.initialize(api2, dict(plan, created=False))
        self.assertEqual(out["disabled_workflows"], [".github/workflows/ci.yml"])

    def test_the_branches_of_the_fork_are_read_from_the_records(self):
        class StateApi:
            def __init__(self, records):
                self.records = records

            def get(self, path):
                import base64
                prefix = "/repos/riseproject-dev/porting-agent/contents/.state/contributions"
                if path == f"{prefix}?ref=main":
                    return [{"type": "file", "name": f"{n}.json"} for n in self.records]
                name = path[len(prefix) + 1:].removesuffix(".json?ref=main")
                data = json.dumps(self.records[name]).encode()
                return {"type": "file", "encoding": "base64", "content": base64.b64encode(data).decode()}
        b = dict(load("example-org--widget--6.json"), fork={
            "name": FORK, "head_ref": self.B[0], "upstream_ref": self.B[1], "base_ref": self.B[2]})
        other = dict(load("example-org--widget--6.json"), fork={
            "name": "riseproject-upstreaming/other", "head_ref": "riscv64-x-dev"})
        records = {"sample-dev--widget--3": load("sample-dev--widget--3.json"), "b": b, "other": other}
        self.assertEqual(provisioning.fork_refs(StateApi(records), FORK),
                         sorted({*self.A, *self.B}))


class ReadApi(collect.Api):
    def __init__(self, inner):
        self.inner = inner

    def get(self, path):
        return self.inner.get(path)


if __name__ == "__main__":
    unittest.main()
