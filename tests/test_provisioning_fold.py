# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The fold of the provisioning pass: the rows the controller takes itself
for a request in `queued.provisioning` (`begin_provisioning`,
`provision_fork`, `record_provisioning_failure`,
`require_provisioning_intervention`), the reconciler's own read of the fork
and the development branch before `provision_fork`, and the human exits of
the provisioning wait."""

import copy
import json
import unittest
from datetime import datetime, timedelta

from pipeline import collect, commands, engine, schemas
from pipeline import lifecycle as lc
from pipeline import tick as tick_module
from pipeline.steps import decide as controller
from tests import helpers
from tests.helpers import (
    NOW,
    OWNER,
    SHA_A,
    SHA_C,
    apply_command,
    contribution,
    policy,
    refusal,
)

POLICY = policy(read_only=False)
T = datetime.fromisoformat(NOW)

FORK = "riseproject-upstreaming/example--proj"
LEGACY = "riseproject-upstreaming/proj"


def provisioning_record(**over):
    """A bound request in `queued.provisioning`: it names no fork yet."""
    rec = contribution(phase="queued", activity="provisioning", fork=None)
    rec.update(over)
    return rec


def outcome(rec, status="provisioned", failure=None, **over):
    """The outcome of the provisioning pass for ``rec`` as the controller
    folds it: a provisioned one carries the reconciler's own read of the fork
    and the development branch."""
    out = {"contribution_id": rec["contribution_id"], "revision": rec["revision"],
           "base_sha": rec["upstream"]["base_sha"], "status": status, "failure": failure,
           "run_id": "77"}
    if status == "provisioned":
        out["read"] = {"repository_id": 2, "name": FORK, "parent_id": 1, "head_sha": SHA_C}
    out.update(over)
    return out


def inputs(at=T, comments=(), provisions=None):
    return controller.Inputs(now=at, comments=list(comments),
                             provisions=provisions or {})


def tick(rec, at=T, comments=(), provisions=None):
    i = inputs(at, comments, provisions)
    return controller.tick(contributions={"c": copy.deepcopy(rec)}, consumed={}, policy=POLICY, inputs=i)


def staged(result, kind):
    return [r for k, r in result.staged if k == kind]


def fold(rec, out, at=T):
    """One tick that folds the outcome ``out`` of the pass for ``rec``."""
    return tick(rec, at, provisions={rec["contribution_id"]: out})


def paused(rec):
    return dict(rec, paused=True, paused_at=NOW, paused_by="human", paused_reason="x")


def failures(rec, count):
    """``rec`` with ``count`` failed calls counted in `github_failures`."""
    return dict(rec, budget=dict(rec["budget"], github_failures=dict(
        lc.fresh_github_failures(), count=count, since=NOW if count else None,
        at=NOW if count else None)))


def failed_calls(rec):
    return rec["budget"]["github_failures"]["count"]


def waiting(kind, counter, **over):
    """A record in the provisioning wait with the pending action ``kind``."""
    return provisioning_record(activity="waiting_human", pending_human_action={
        "kind": kind, "requested_at": NOW, "reminded_at": None, "escalated_at": None,
        "counter": counter}, **over)


class TestProvisioningBegins(unittest.TestCase):
    def idle(self, **over):
        return contribution(phase="queued", activity="idle", fork=None, **over)

    def test_a_bound_request_begins_provisioning(self):
        rec = self.idle()
        result = tick(rec)
        [event] = staged(result, "events")
        self.assertEqual((event["kind"], event["cause"]),
                         ("begin_provisioning", {"type": "tick", "id": f"tick-r{rec['revision']}"}))
        self.assertFalse(event["revision_bumped"])
        [begun] = staged(result, "contributions")
        self.assertEqual(engine.state_key(begun), "queued.provisioning")
        self.assertEqual((begun["fork"], begun["revision"]), (None, rec["revision"]))
        self.assertNotIn("active_operation_id", begun)
        # Nothing is launched: the pass of a later run creates the fork from
        # the committed state, and the tick stages the record and its event
        # only.
        self.assertEqual({kind for kind, _record in result.staged}, {"contributions", "events"})
        self.assertEqual(result.report["provisioning"], [])
        self.assertNotIn("provision_requests", result.report)

    def test_not_begun_while_paused_or_unbound(self):
        unbound = self.idle()
        unbound["upstream"] = dict(unbound["upstream"], repository_id=None, base_sha=None)
        for name, rec, why in (
                ("paused", paused(self.idle()), "contribution is paused"),
                ("unbound", unbound, "upstream identity and base not bound")):
            with self.subTest(case=name):
                result = tick(rec)
                self.assertEqual((staged(result, "events"), staged(result, "contributions")),
                                 ([], []))
                [deferred] = result.report["deferred"]
                self.assertIn(why, deferred["why"])

    def test_an_outcome_is_not_folded_in_the_tick_that_begins(self):
        rec = self.idle()
        result = fold(rec, outcome(rec))
        self.assertEqual([e["kind"] for e in staged(result, "events")], ["begin_provisioning"])
        self.assertEqual(result.report["provisioning"],
                         [{"contribution": rec["contribution_id"], "status": "provisioned",
                           "failure": None, "folded": False}])
        self.assertIsNone(staged(result, "contributions")[-1]["fork"])


class TestProvisioningFold(unittest.TestCase):
    HOSTILE = "@everyone **pwned** [x](https://evil.example) " + "<!-- -->" * 80

    def test_a_provisioned_outcome_takes_provision_fork(self):
        rec = failures(provisioning_record(), 2)
        result = fold(rec, outcome(rec))
        self.assertEqual(result.report["provisioning"],
                         [{"contribution": rec["contribution_id"], "status": "provisioned",
                           "failure": None, "folded": True}])
        event = staged(result, "events")[0]
        self.assertEqual((event["kind"], event["cause"]),
                         ("provision_fork", {"type": "tick", "id": f"provision-r{rec['revision']}-3"}))
        self.assertEqual({k: event["details"][k] for k in ("to_state", "fork", "head", "reused")},
                         {"to_state": "planning.idle", "fork": FORK, "head": SHA_C,
                          "reused": False})
        self.assertFalse(event["revision_bumped"])
        provisioned = staged(result, "contributions")[0]
        self.assertEqual(engine.state_key(provisioned), "planning.idle")
        self.assertEqual(provisioned["fork"], {"repository_id": 2, "name": FORK,
                                               "head_ref": "riscv64-dev", "head_sha": SHA_C,
                                               "pr_number": None})
        # The row starts `github_failures` again.
        self.assertEqual(provisioned["budget"]["github_failures"], lc.fresh_github_failures())
        self.assertEqual(provisioned["revision"], rec["revision"])
        # Planning is requested only now that the fork exists.
        self.assertEqual([e["kind"] for e in staged(result, "events")][1:], ["dispatch_planning"])
        self.assertEqual(staged(result, "contributions")[-1]["fork"], provisioned["fork"])

    def test_a_recorded_fork_is_kept_with_its_head_and_pr(self):
        rec = contribution(phase="queued", activity="provisioning")
        rec["fork"] = dict(rec["fork"], name=FORK, pr_number=4)
        out = outcome(rec)
        out["read"] = dict(out["read"], head_sha=SHA_A)
        result = fold(rec, out)
        event = staged(result, "events")[0]
        self.assertEqual((event["kind"], event["details"]["reused"], event["details"]["head"]),
                         ("provision_fork", True, SHA_A))
        self.assertEqual(staged(result, "contributions")[0]["fork"], rec["fork"])
        # Another repository at the name is not the recorded fork.
        other = outcome(rec)
        other["read"] = dict(other["read"], repository_id=9)
        result = fold(rec, other)
        [event] = staged(result, "events")
        self.assertEqual((event["kind"], event["details"]["failure"]),
                         ("record_provisioning_failure", "readback"))

    def test_an_outcome_the_controller_cannot_read_back_is_a_temporary_failure(self):
        rec = provisioning_record()
        good = outcome(rec)["read"]
        for name, read in (("no read", None),
                           ("another head", dict(good, head_sha=SHA_A)),
                           ("another parent", dict(good, parent_id=7)),
                           ("another name", dict(good, name="riseproject-upstreaming/other")),
                           ("no repository id", dict(good, repository_id=None)),
                           ("no head", dict(good, head_sha=None))):
            with self.subTest(case=name):
                out = outcome(rec)
                if read is None:
                    del out["read"]
                else:
                    out["read"] = read
                result = fold(rec, out)
                self.assertEqual(result.report["provisioning"],
                                 [{"contribution": rec["contribution_id"], "status": "temporary",
                                   "failure": "readback", "folded": True}])
                [event] = staged(result, "events")
                self.assertEqual((event["kind"], event["details"]["failure"]),
                                 ("record_provisioning_failure", "readback"))
                [kept] = staged(result, "contributions")
                self.assertEqual((engine.state_key(kept), kept["fork"]),
                                 ("queued.provisioning", None))

    def test_temporary_failures_are_counted_until_github_failures_is_exhausted(self):
        limit = lc.budget_limit("github_failures", POLICY)
        self.assertEqual(limit, 3)
        rec = provisioning_record()
        for attempt in range(1, limit + 1):
            result = fold(rec, outcome(rec, "temporary", "read"))
            [event] = staged(result, "events")
            self.assertEqual((event["kind"], event["cause"]["id"]),
                             ("record_provisioning_failure",
                              f"provision-r{rec['revision']}-{attempt}"))
            self.assertEqual({k: event["details"][k] for k in ("charged", "failure", "attempt")},
                             {"charged": ["github_failures"], "failure": "read",
                              "attempt": attempt})
            [rec] = staged(result, "contributions")
            self.assertEqual((engine.state_key(rec), failed_calls(rec),
                              rec["pending_human_action"]),
                             ("queued.provisioning", attempt, None))
            # A failed call of the pass is no failed read of the upstream.
            self.assertEqual((rec["budget"]["github_failures"]["reads"],
                              rec["budget"]["github_failures"]["repository"]), (0, 0))
            self.assertFalse(engine.only_reads_counted(rec))
        # The next temporary failure waits for a human, and names the counter.
        result = fold(rec, outcome(rec, "temporary", "unconfirmed"))
        self.assertEqual(result.report["provisioning"],
                         [{"contribution": rec["contribution_id"], "status": "temporary",
                           "failure": "unconfirmed", "folded": True}])
        [event] = staged(result, "events")
        self.assertEqual((event["kind"], event["cause"]["type"]),
                         ("exhaust_github_failures", "tick"))
        self.assertEqual({k: event["details"][k]
                          for k in ("failure", "attempts", "pending_human_action")},
                         {"failure": "unconfirmed", "attempts": limit,
                          "pending_human_action": lc.PROVISIONING_EXHAUSTED})
        self.assertNotIn("charged", event["details"])
        [wait] = staged(result, "contributions")
        self.assertEqual(engine.state_key(wait), "queued.waiting_human")
        self.assertEqual((wait["pending_human_action"]["kind"],
                          wait["pending_human_action"]["counter"]),
                         (lc.PROVISIONING_EXHAUSTED, "github_failures"))
        self.assertEqual(failed_calls(wait), limit)
        # The wait is left only by its rows: a later outcome is not folded.
        late = fold(wait, outcome(wait), T + timedelta(hours=1))
        self.assertEqual((staged(late, "events"), late.report["provisioning"][0]["folded"]),
                         ([], False))

    def test_a_definite_failure_waits_at_once(self):
        rec = provisioning_record()
        result = fold(rec, outcome(rec, "failed", "branch_conflict", reason="unexpected work"))
        self.assertEqual(result.report["provisioning"],
                         [{"contribution": rec["contribution_id"], "status": "failed",
                           "failure": "branch_conflict", "reason": "unexpected work",
                       "folded": True}])
        [event] = staged(result, "events")
        self.assertEqual((event["kind"], event["cause"]["type"], event["details"]["failure"]),
                         ("require_provisioning_intervention", "tick", "branch_conflict"))
        [wait] = staged(result, "contributions")
        self.assertEqual(engine.state_key(wait), "queued.waiting_human")
        self.assertEqual((wait["pending_human_action"]["kind"],
                          wait["pending_human_action"]["counter"]),
                         (lc.PROVISIONING_FAILED, None))
        # A definite failure is not charged.
        self.assertEqual(wait["budget"]["github_failures"], lc.fresh_github_failures())
        self.assertEqual(controller.reminder_details(wait), {
            "pending_human_action": lc.PROVISIONING_FAILED, "requested_at": NOW,
            "previous_reminder_at": None})

    def test_an_unknown_code_is_closed_and_the_reason_is_never_stored(self):
        rec = provisioning_record()
        result = fold(rec, outcome(rec, "failed", "../../x", reason=self.HOSTILE,
                                   clash={"case": "not_a_fork", "fork": "@everyone"}))
        [event] = staged(result, "events")
        self.assertEqual(event["details"]["failure"], "other")
        self.assertNotIn("clash", event["details"])
        result2 = fold(rec, outcome(rec, "temporary", "<script>", reason=self.HOSTILE))
        [event2] = staged(result2, "events")
        self.assertEqual(event2["details"]["failure"], "error")
        stored = json.dumps(result.staged) + json.dumps(result2.staged)
        for fragment in ("@everyone", "pwned", "evil.example", "../../x", "<script>"):
            self.assertNotIn(fragment, stored)

    def test_an_outcome_that_does_not_name_the_record_is_not_folded(self):
        rec = provisioning_record()
        cases = {
            "another revision": (rec, outcome(rec, revision=rec["revision"] + 1)),
            "another base": (rec, outcome(rec, base_sha=SHA_A)),
            "refused": (rec, outcome(rec, "refused")),
            "unknown status": (rec, outcome(rec, "exploded")),
            "not in queued.provisioning": (waiting(lc.PROVISIONING_FAILED, None),
                                           outcome(rec, "failed", "settings")),
        }
        for name, (record, out) in cases.items():
            with self.subTest(case=name):
                result = fold(record, out)
                self.assertEqual(result.staged, [])
                self.assertEqual(result.report["provisioning"],
                                 [{"contribution": rec["contribution_id"], "status": out["status"],
                                   "failure": out["failure"], "folded": False}])

    def test_the_report_gives_the_reason_of_a_failure(self):
        rec = provisioning_record()
        result = fold(rec, outcome(rec, "failed", "workflows",
                                   reason="unexpected inherited workflow path"))
        self.assertEqual(result.report["provisioning"][0]["reason"],
                         "unexpected inherited workflow path")
        self.assertNotIn("reason", fold(rec, outcome(rec)).report["provisioning"][0])

    def test_an_outcome_is_not_folded_while_the_upstream_is_unread(self):
        rec = provisioning_record()
        res = controller.TickResult()
        res.report["provisioning"] = []
        controller._fold_provisioning(rec, outcome(rec), {"c": rec}, res, NOW, POLICY,
                                      blocked=True)
        self.assertEqual((res.staged, res.report["provisioning"][0]["folded"]), ([], False))

    def test_no_row_is_taken_while_paused(self):
        rec = paused(provisioning_record())
        for out in (outcome(rec), outcome(rec, "temporary", "read"),
                    outcome(rec, "failed", "settings")):
            with self.subTest(status=out["status"]):
                result = fold(rec, out)
                self.assertEqual((staged(result, "events"), staged(result, "contributions")),
                                 ([], []))
                self.assertFalse(result.report["provisioning"][0]["folded"])
                self.assertIn({"contribution": rec["contribution_id"],
                               "why": "contribution is paused"}, result.report["deferred"])
        for facts in ({"provisioning_blocked"}, {"provisioning_failed_temporarily"}):
            self.assertIn("paused", refusal(rec, "require_provisioning_intervention",
                                            policy=POLICY, now=NOW, facts=facts))

    def test_the_rows_need_their_facts(self):
        rec = provisioning_record()
        self.assertIn("read both back", refusal(rec, "provision_fork", policy=POLICY, now=NOW))
        self.assertIsNotNone(refusal(rec, "record_provisioning_failure", policy=POLICY, now=NOW))
        self.assertIsNotNone(refusal(rec, "require_provisioning_intervention", policy=POLICY,
                                     now=NOW))
        # A temporary failure takes the intervention only once the budget is spent.
        self.assertIsNotNone(refusal(rec, "require_provisioning_intervention", policy=POLICY,
                                     now=NOW, facts={"provisioning_failed_temporarily"}))

class TestProvisioningReadback(unittest.TestCase):
    """The reconciler reads the fork and the development branch itself before
    the controller takes `provision_fork`."""

    class Api:
        def __init__(self, head=SHA_C, parent=1, missing=(), failing=()):
            self.head, self.parent, self.missing, self.calls = head, parent, missing, []
            self.failing = failing

        def get(self, path):
            self.calls.append(path)
            if path in self.failing:
                raise collect.CollectError(f"GET {path}: HTTP 502")
            if any(path.endswith(m) for m in self.missing):
                raise collect.CollectError(f"GET {path}: HTTP 404")
            if path.endswith("/branches/riscv64-dev"):
                return {"name": "riscv64-dev", "commit": {
                    "sha": self.head, "commit": {"tree": {"sha": "d" * 40}}, "parents": []}}
            return {"id": 2, "full_name": FORK, "fork": True, "parent": {"id": self.parent},
                    "default_branch": "main", "archived": False}

    def reported(self, rec, **over):
        out = outcome(rec, **over)
        out.pop("read", None)
        return out

    def test_the_read_is_of_the_fork_of_the_bound_upstream(self):
        rec = provisioning_record()
        api = self.Api()
        out = tick_module.read_provision(api, self.reported(rec), rec)
        self.assertEqual(out["read"], {"repository_id": 2, "name": FORK, "parent_id": 1,
                                       "head_sha": SHA_C})
        self.assertEqual(api.calls, [f"/repos/{FORK}", f"/repos/{FORK}/branches/riscv64-dev"])

    def test_a_fork_at_the_legacy_name_is_read_when_the_default_name_has_none(self):
        rec = provisioning_record()
        api = self.Api(missing=(f"/repos/{FORK}",))
        out = tick_module.read_provision(api, self.reported(rec), rec)
        self.assertEqual(api.calls, [f"/repos/{FORK}", f"/repos/{LEGACY}",
                                     f"/repos/{LEGACY}/branches/riscv64-dev"])
        self.assertIn("read", out)
        # The controller takes the fork at either name of the upstream.
        legacy = dict(outcome(rec), read=dict(outcome(rec)["read"], name=LEGACY))
        self.assertEqual(staged(fold(rec, legacy), "events")[0]["kind"], "provision_fork")

    def test_a_failed_read_or_a_failed_pass_adds_no_read(self):
        rec = provisioning_record()
        for missing in ((f"/repos/{FORK}", f"/repos/{LEGACY}"), ("/branches/riscv64-dev",)):
            out = tick_module.read_provision(self.Api(missing=missing), self.reported(rec), rec)
            self.assertNotIn("read", out)
        # A read of the default name that fails otherwise reads no other name.
        api = self.Api(failing=(f"/repos/{FORK}",))
        self.assertNotIn("read", tick_module.read_provision(api, self.reported(rec), rec))
        self.assertEqual(api.calls, [f"/repos/{FORK}"])
        for status, failure in (("failed", "settings"), ("temporary", "read")):
            api = self.Api()
            reported = self.reported(rec, status=status, failure=failure)
            self.assertEqual(tick_module.read_provision(api, reported, rec), reported)
            self.assertEqual(api.calls, [])

    def reconcile_tick(self, rec, api, provision):
        snap = tick_module.Snapshot({"c": rec}, {}, {})
        original = collect.repository
        try:
            collect.repository = lambda a, name: {"id": 2, "full_name": name, "parent_id": 1}
            if not isinstance(provision, dict) or "contribution_id" in provision:
                provision = helpers.provisions(provision)
            return tick_module.tick(api, snap, policy=POLICY, now=T, publications=[], act=helpers.act(provision),
                                  observe=False)
        finally:
            collect.repository = original

    def test_the_tick_folds_the_outcome_on_its_own_read(self):
        rec = provisioning_record()
        result = self.reconcile_tick(rec, self.Api(), self.reported(rec))
        self.assertEqual(result.report["provisioning"],
                         [{"contribution": rec["contribution_id"], "status": "provisioned",
                           "failure": None, "folded": True}])
        self.assertEqual(staged(result, "events")[0]["kind"], "provision_fork")
        self.assertEqual(staged(result, "contributions")[-1]["fork"]["name"], FORK)

    def test_a_branch_that_is_not_at_the_base_is_not_provisioned(self):
        rec = provisioning_record()
        for api in (self.Api(head=SHA_A), self.Api(parent=7),
                    self.Api(missing=("/branches/riscv64-dev",))):
            result = self.reconcile_tick(rec, api, self.reported(rec))
            [event] = staged(result, "events")
            self.assertEqual((event["kind"], event["details"]["failure"]),
                             ("record_provisioning_failure", "readback"))

    def test_no_outcome_or_one_of_an_unknown_request_folds_nothing(self):
        rec = provisioning_record()
        cid = rec["contribution_id"]
        for provision in ({}, {cid: "text"}, {cid: self.reported(rec, contribution_id="other--proj/1")},
                          {"other--proj/1": self.reported(rec, contribution_id="other--proj/1")}):
            result = self.reconcile_tick(rec, self.Api(), provision)
            self.assertEqual((result.report["provisioning"], staged(result, "events")), ([], []))


# --------------------------------------------------------------------------
# Every wait of provisioning has a human exit


def exhausted_wait():
    """Temporary failures until `github_failures` is exhausted: the record
    in `queued.waiting_human`."""
    rec, at = provisioning_record(), T
    while engine.state_key(rec) != "queued.waiting_human":
        at += timedelta(minutes=5)
        rec = staged(fold(rec, outcome(rec, "temporary", "read"), at), "contributions")[-1]
    return rec, at


def human(text, cid=50):
    return {"issue_number": 12, "comment": {"id": cid, "user": dict(OWNER), "created_at": NOW,
                                            "body": text}}


def command_tick(rec, at, text):
    """One tick that applies the command ``text`` from the tracking issue."""
    result = tick(rec, at, comments=[human(text)])
    [receipt] = staged(result, "commands")
    records = staged(result, "contributions")
    return receipt, (records[-1] if records else rec), result


class TestProvisioningWaitExits(unittest.TestCase):
    def waits(self):
        """Every wait of provisioning the pipeline reaches."""
        rec, _at = exhausted_wait()
        yield "github_failures exhausted", rec, "github_failures"
        failed = provisioning_record()
        folded = fold(failed, outcome(failed, "failed", "fork_mismatch"))
        yield "definite failure", staged(folded, "contributions")[-1], None

    def test_every_provisioning_wait_has_a_human_exit(self):
        for name, rec, counter in self.waits():
            with self.subTest(wait=name):
                self.assertEqual(engine.state_key(rec), "queued.waiting_human")
                self.assertEqual(rec["pending_human_action"]["counter"], counter)
                resume = f'/upstreaming resume revision={rec["revision"]} reason="x"'
                receipt, resumed, result = command_tick(rec, T + timedelta(days=1), resume)
                self.assertEqual(receipt["result"], "accepted", receipt)
                # The resume returns to `queued.idle`, and the same tick begins
                # provisioning again.
                self.assertEqual([e["kind"] for e in staged(result, "events")],
                                 ["resume_provisioning", "begin_provisioning"])
                self.assertEqual([engine.state_key(r) for r in staged(result, "contributions")],
                                 ["queued.idle", "queued.provisioning"])
                self.assertEqual(resumed["revision"], rec["revision"] + 1)
                self.assertIsNone(resumed["pending_human_action"])
                self.assertEqual(failed_calls(resumed), 0)
                # The next pass is folded at the new revision only.
                old = fold(resumed, outcome(rec))
                self.assertEqual((staged(old, "events"), old.report["provisioning"][0]["folded"]),
                                 ([], False))
                new = fold(resumed, outcome(resumed))
                self.assertEqual(staged(new, "events")[0]["kind"], "provision_fork")
                # Paused in the wait: one resume clears the flag, the next one
                # leaves the wait.
                held = apply_command(rec, commands.parse('/upstreaming pause reason="x"'),
                                     policy_=POLICY).record
                first = apply_command(held, commands.parse(resume), policy_=POLICY)
                self.assertEqual((first.accepted, first.verb), (True, "resume_pause"))
                second = apply_command(first.record, commands.parse(
                    f'/upstreaming resume revision={first.record["revision"]} reason="x"'),
                    policy_=POLICY)
                self.assertEqual((second.accepted, second.verb), (True, "resume_provisioning"))
                self.assertEqual(engine.state_key(second.record), "queued.idle")
                park = apply_command(rec, commands.parse('/upstreaming park reason="x"'),
                                     policy_=POLICY)
                self.assertTrue(park.accepted, park.reason)
                self.assertEqual(engine.state_key(park.record), "parked.idle")

    def test_the_resume_restarts_only_the_counter_the_wait_names(self):
        rec, _at = exhausted_wait()
        cmd = commands.parse(f'/upstreaming resume revision={rec["revision"]} reason="fixed"')
        out = apply_command(rec, cmd, policy_=POLICY)
        self.assertEqual((out.accepted, out.verb), (True, "resume_provisioning"), out.reason)
        self.assertEqual(out.restarted, {"counter": "github_failures",
                                         "count": lc.budget_limit("github_failures", POLICY)})
        self.assertEqual(out.record["budget"]["github_failures"], lc.fresh_github_failures())
        failed = failures(waiting(lc.PROVISIONING_FAILED, None), 2)
        out = apply_command(failed, commands.parse(
            f'/upstreaming resume revision={failed["revision"]} reason="fixed"'), policy_=POLICY)
        self.assertEqual((out.accepted, out.verb), (True, "resume_provisioning"), out.reason)
        self.assertEqual(failed_calls(out.record), 2)

    def test_a_stale_wait_is_resumed_and_reminded_like_a_fresh_one(self):
        # However long the wait of provisioning lasted, its resume returns
        # to `queued.idle` by `resume_provisioning`, and nothing fences it or
        # `park`.
        rec, _at = exhausted_wait()
        stale = T + timedelta(days=60)
        [reminder] = staged(tick(rec, stale), "events")
        self.assertEqual((reminder["kind"], reminder["details"]["pending_human_action"]),
                         ("record_reminder", lc.PROVISIONING_EXHAUSTED))
        self.assertNotIn("operation", reminder["details"])
        out = apply_command(rec, commands.parse(
            f'/upstreaming resume revision={rec["revision"]} reason="x"'), policy_=POLICY,
            now=stale.isoformat())
        self.assertEqual((out.accepted, out.verb), (True, "resume_provisioning"), out.reason)
        park = apply_command(rec, commands.parse('/upstreaming park reason="x"'), policy_=POLICY,
                             now=stale.isoformat())
        self.assertTrue(park.accepted, park.reason)


class TestProvisioningBudget(unittest.TestCase):
    def test_exhaustion_waits_for_the_end_of_a_pause(self):
        limit = lc.budget_limit("github_failures", POLICY)
        spent = failures(provisioning_record(), limit)
        held = paused(spent)
        # Not while paused, by the row's guard, whatever the failure.
        result = fold(held, outcome(held, "temporary", "read"))
        self.assertEqual(result.staged, [])
        self.assertIn("paused", refusal(held, "exhaust_github_failures",
                                        policy=POLICY, now=NOW,
                                        facts={"provisioning_failed_temporarily"}))
        # Within the budget the same fact does not take the row.
        self.assertEqual(refusal(provisioning_record(), "exhaust_github_failures",
                                 policy=POLICY, now=NOW,
                                 facts={"provisioning_failed_temporarily"}),
                         "github_failures remains")
        # A temporary failure never takes the row of a definite one, whatever
        # the count.
        self.assertIsNotNone(refusal(spent, "require_provisioning_intervention",
                                     policy=POLICY, now=NOW,
                                     facts={"provisioning_failed_temporarily"}))
        # The first failed pass after the pause ends takes the row.
        out = apply_command(held, commands.parse(
            f'/upstreaming resume revision={held["revision"]} reason="x"'), policy_=POLICY)
        self.assertEqual((out.accepted, out.verb), (True, "resume_pause"))
        result = fold(out.record, outcome(out.record, "temporary", "read"))
        [event] = staged(result, "events")
        self.assertEqual(event["kind"], "exhaust_github_failures")
        wait = staged(result, "contributions")[-1]
        self.assertEqual((wait["pending_human_action"]["kind"],
                          wait["pending_human_action"]["counter"]),
                         (lc.PROVISIONING_EXHAUSTED, "github_failures"))

    def test_every_pending_action_of_the_provisioning_wait_is_resumable(self):
        written = {kind for kind, _counter in controller.PROVISIONING_WAITS}
        self.assertEqual(written, (lc.pending_kinds("queued.waiting_human") - {""})
                         | {lc.PROVISIONING_EXHAUSTED, lc.PROVISIONING_FAILED})
        for kind, counter in sorted(controller.PROVISIONING_WAITS, key=str):
            rec = waiting(kind, counter)
            with self.subTest(kind=kind, counter=counter):
                schemas.validate("contribution", rec)
                out = apply_command(rec, commands.parse(
                    f'/upstreaming resume revision={rec["revision"]} reason="fixed"'),
                    policy_=POLICY)
                self.assertEqual((out.accepted, out.verb), (True, "resume_provisioning"),
                                 out.reason)
                self.assertEqual(engine.state_key(out.record), "queued.idle")
        rec = waiting("something_else", None)
        out = apply_command(rec, commands.parse(
            f'/upstreaming resume revision={rec["revision"]} reason="fixed"'), policy_=POLICY)
        self.assertFalse(out.accepted)
        self.assertIn("not established: the prerequisite is corrected", out.reason)
        self.assertTrue(apply_command(rec, commands.parse('/upstreaming park reason="x"'),
                                      policy_=POLICY).accepted)


if __name__ == "__main__":
    unittest.main()
