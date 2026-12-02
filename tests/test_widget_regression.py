# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The stall of sample-dev--widget/3, replayed from the live record and its
worker report (``tests/fixtures/live-widget``).

The publication of revision 3 widened the patch scope past the bound and
the fold crashed (`SchemaError`), so the controller paused the
contribution in `development.fix_needed`. While it was paused the moved
head was recorded (`record_head_change`, an observation the mask did not
refuse), which bumped the revision and entered `development.waiting_ci`
without a development PR and without a published artifact; the planner
skipped such a record forever. The record is committed in that shape:
paused by the controller, `development.waiting_ci`, revision 4, no PR.

What stops each step now: the widening keeps the scope within its bound,
the mask of the flag refuses the head change while paused, the CI wait
requires the development PR, the controller resumes its own stop once the
pipeline code changed, and a record that breaks its state takes the row
that heals it, here the existing wait on a development PR that does not
match, which the human resume leaves for `development.fix_needed`, where
the controller opens the PR of the head in its next pass.
"""

from __future__ import annotations

import contextlib
import copy
import io
import json
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

import capacity
import commands
import common
import controller
import effects
import engine
import lifecycle as lc
import reconcile
import status_ledger
from tests import helpers
from tests.helpers import OWNER, apply_command, policy
from tests.test_late_results import ci_snapshot

FIXTURES = Path(__file__).parent / "fixtures/live-widget"
POLICY = policy()
T = datetime.fromisoformat("2026-11-24T08:00:00+00:00")
VERSION = "a" * 64
CID = "sample-dev--widget/3"


def live() -> dict:
    """The live record, as the controller reads it under the current names
    and without the field the record schema retired since it was committed
    (`active_operation_id`, null in it)."""
    named = engine.with_current_names(json.loads((FIXTURES / "contribution.json").read_text()))[0]
    record, added, removed = engine.with_defaults(named)
    assert (added, removed) == ([], ["active_operation_id"]), (added, removed)
    return record


def report() -> dict:
    return json.loads((FIXTURES / "report.json").read_text())


HEAD = live()["fork"]["head_sha"]
BASE = live()["upstream"]["base_sha"]


def tick(rec: dict, *, now=T, pipeline=VERSION, observe=False, head=HEAD, effect_outcomes=None):
    snapshot = reconcile.Snapshot({"c": copy.deepcopy(rec)}, {}, {},
                                  {report()["evidence_id"]: report()})
    with mock.patch("observe_ci.collect.branch_head", return_value={"head": head}), \
            mock.patch("observe_ci.collect.development_review_feedback", return_value=None), \
            mock.patch("observe_ci.collect.ci_snapshot", return_value=ci_snapshot(head, "pending")), \
            contextlib.redirect_stderr(io.StringIO()):
        return reconcile.tick(helpers.NoReadApi() if observe else None, snapshot, policy=POLICY,
                              now=now, publications=[], pressure=capacity.Pressure(ok=True),
                              observe=observe, pipeline=pipeline,
                              effect_outcomes=effect_outcomes)


def opened(rec: dict, number: int = 3, head: str | None = None) -> dict:
    """The outcome of the effects pass that opened the development PR of the
    head and read it back (``effects.run``), by contribution."""
    return {rec["contribution_id"]: effects._outcome(
        rec, effects.DEVELOPMENT_PR, effects.CONFIRMED, head=head or HEAD, pr_number=number,
        adopted=False, details={})}


def failed(rec: dict) -> dict:
    """The outcome of a pass in which a call for the development PR failed."""
    return {rec["contribution_id"]: effects._outcome(
        rec, effects.DEVELOPMENT_PR, effects.FAILED,
        reason="DevPRError: development PR API HTTP 502")}


def final(output, rec: dict) -> dict:
    staged = [r for kind, r in output.staged if kind == "contributions"]
    return staged[-1] if staged else rec


def kinds(output) -> list[str]:
    return [e["kind"] for kind, e in output.staged if kind == "events"]


class TestTheCrashIsGone(unittest.TestCase):
    def test_a_widening_past_the_bound_keeps_the_scope_and_says_why(self):
        scope = live()["scope_paths"]
        many = [f"pkg/new/file{i}.go" for i in range(common.SCOPE_PATHS_MAX)]
        kept, added, why = reconcile.extended_scope(scope, many)
        self.assertEqual((kept, added), (scope, []))
        self.assertIn("did not join the scope", why)
        # The files the report of revision 3 changed widen it within the bound.
        widened, added, why = reconcile.extended_scope(scope, report()["data"]["changed_files"])
        self.assertIsNone(why)
        self.assertLessEqual(len(widened), common.SCOPE_PATHS_MAX)
        self.assertEqual(widened[:len(scope)], scope)


class TestThePauseHoldsTheHead(unittest.TestCase):
    def paused_before_the_head_change(self) -> dict:
        """The record as the controller paused it: `development.fix_needed`
        at revision 3, on the base, without a development PR."""
        rec = live()
        rec.update(activity="fix_needed", revision=3)
        rec["fork"] = dict(rec["fork"], head_sha=BASE)
        return rec

    def test_the_head_change_is_refused_while_paused_and_changes_nothing(self):
        rec = self.paused_before_the_head_change()
        before = copy.deepcopy(rec)
        kwargs = {"policy": POLICY, "now": T.isoformat(), "facts": {"fork_head_changed"},
                  "values": {"fork.head_sha": HEAD}}
        checked = engine.preconditions(rec, "record_head_change", **kwargs)
        self.assertEqual(checked.kind, engine.Refusal.PAUSED)
        out = engine.try_apply_transition(rec, "record_head_change", **kwargs)
        self.assertEqual(out, checked)
        self.assertEqual(rec, before)

    def test_after_the_resume_the_head_gets_its_pr_before_ci_is_awaited(self):
        rec = self.paused_before_the_head_change()
        resumed = engine.try_apply_transition(rec, "resume_pause", policy=POLICY,
                                              now=T.isoformat(),
                                              facts={"pipeline_changed_since_pause"})
        self.assertIsInstance(resumed, engine.Applied)
        self.assertFalse(resumed.record["paused"])
        self.assertEqual(resumed.record["revision"], 4)
        # The CI wait requires the development PR: the head change is not
        # taken without one ...
        moved = engine.try_apply_transition(
            resumed.record, "record_head_change", policy=POLICY, now=T.isoformat(),
            facts={"fork_head_changed"}, values={"fork.head_sha": HEAD})
        self.assertEqual((moved.kind, moved.guard),
                         (engine.Refusal.GUARD_UNMET, lc.DEVELOPMENT_PR_RECORDED))
        # ... and the controller opens the PR of the observed head first:
        # the effect of its next pass, for the head it reads on the branch,
        # and no task is requested on the branch before that.
        self.assertEqual(controller.pushed_head_without_pr(resumed.record, None, HEAD), HEAD)
        self.assertEqual(effects.due(resumed.record, POLICY, T), effects.DEVELOPMENT_PR)
        self.assertEqual(effects.pr_head_due(resumed.record, HEAD), HEAD)
        out = tick(resumed.record, observe=True)
        self.assertEqual((kinds(out), out.report["requested_effects"]), ([], []))
        self.assertIn(f"the development PR of {HEAD} is opened first",
                      [d["why"] for d in out.report["controller"]["deferred"]])
        # Its read-back records the PR and CI is awaited on the head.
        out = tick(resumed.record, effect_outcomes=opened(resumed.record))
        self.assertEqual(kinds(out), ["open_development_pr"])
        waiting = final(out, resumed.record)
        self.assertEqual((engine.state_key(waiting), waiting["fork"]["pr_number"]),
                         ("development.waiting_ci", 3))

    def test_a_head_on_the_base_opens_no_pr(self):
        rec = self.paused_before_the_head_change()
        self.assertIsNone(controller.pushed_head_without_pr(rec, None, BASE))
        self.assertIsNone(effects.pr_head_due(dict(rec, paused=False), BASE))


class TestTheLiveRecordHeals(unittest.TestCase):
    def test_the_committed_record_breaks_the_ci_wait(self):
        rec = live()
        self.assertEqual((engine.state_key(rec), rec["revision"], rec["paused"],
                          rec["paused_by"], rec["fork"]["pr_number"]),
                         ("development.waiting_ci", 4, True, "controller", None))
        self.assertEqual(engine.invariant_problems(rec),
                         [("dev_pr", "no development PR is recorded")])
        self.assertNotIn("paused_at_commit", rec)

    def test_the_first_tick_resumes_and_the_next_pass_opens_the_pr_of_its_head(self):
        out = tick(live())
        self.assertEqual(kinds(out), ["resume_pause"])
        rec = final(out, live())
        self.assertEqual((engine.state_key(rec), rec["revision"], rec["paused"]),
                         ("development.waiting_ci", 5, False))
        self.assertIsNone(rec["fork"]["pr_number"])
        self.assertEqual(out.report["resumed_after_error"], [{"contribution": CID, "revision": 5}])
        [violation] = out.report["invariant_violations"]
        self.assertEqual((violation["invariant"], violation["heal"]),
                         ("dev_pr", "open_development_pr"))
        [alert] = [a for a in out.report["controller"]["alerts"]
                   if "invariant violation" in a.get("alert", "")]
        self.assertIn(f"healing: the controller opens the development PR of {HEAD}", alert["alert"])
        [resume] = [e for k, e in out.staged if k == "events" and e["kind"] == "resume_pause"]
        self.assertIn("since the pipeline code changed",
                      status_ledger.render(resume, rec, "https://github.com/o/r/actions/runs/1"))
        # The tick makes no call: the PR of the recorded head is the effect
        # of the next pass of the controller.
        self.assertEqual(out.report["effects"], [])
        self.assertEqual(effects.due(rec, POLICY, T), effects.DEVELOPMENT_PR)
        self.assertEqual(effects.pr_head_due(rec, HEAD), HEAD)
        self.assertEqual(effects.pr_head_due(rec, None), HEAD)
        # A tick without an outcome changes nothing.
        again = tick(rec, now=T + timedelta(minutes=10))
        self.assertEqual(again.staged, [])
        # The read-back of the PR records it in place and heals the record.
        healed = tick(rec, now=T + timedelta(minutes=10), effect_outcomes=opened(rec))
        self.assertEqual(kinds(healed), ["open_development_pr"])
        after = final(healed, rec)
        self.assertEqual((engine.state_key(after), after["fork"]["pr_number"], after["revision"]),
                         ("development.waiting_ci", 3, rec["revision"]))
        self.assertEqual(engine.invariant_problems(after), [])
        self.assertEqual(healed.report["effects"], [
            {"contribution": CID, "effect": "development_pr", "status": "confirmed",
             "folded": True, "verb": "open_development_pr"}])
        self.assertIsNone(effects.due(after, POLICY, T))

    def test_the_heal_rows_are_the_development_pr_row_with_the_wait_as_the_fallback(self):
        self.assertEqual(lc.INVARIANTS["dev_pr"].heal,
                         ("open_development_pr", "record_pr_mismatch"))

    def test_a_head_that_cannot_get_a_pr_waits_for_a_human(self):
        rec = live()
        rec["fork"] = dict(rec["fork"], head_sha=BASE)
        out = tick(rec)
        self.assertEqual(kinds(out), ["resume_pause", "record_pr_mismatch"])
        healed = final(out, rec)
        self.assertEqual((engine.state_key(healed), healed["pending_human_action"]["kind"]),
                         ("development.waiting_human", "development_pr_mismatch"))
        self.assertEqual(engine.invariant_problems(healed), [])
        [event] = [e for k, e in out.staged if k == "events" and e["kind"] == "record_pr_mismatch"]
        self.assertEqual(event["details"]["invariant"], "dev_pr")
        text = status_ledger.render(event, healed, "https://github.com/o/r/actions/runs/1")
        self.assertIn("CI is awaited only on a development PR", text)
        resumed = apply_command(healed, commands.parse(
            f"/upstreaming resume contribution={CID} revision=5 reason=retry"),
            actor=OWNER, now=T.isoformat())
        self.assertTrue(resumed.accepted, resumed.reason)
        self.assertEqual(engine.state_key(resumed.record), "development.fix_needed")

    def test_calls_spent_without_a_read_back_wait_for_a_human_who_resumes_to_fix_needed(self):
        first = tick(live())
        rec = final(first, live())
        limit = lc.budget_limit("github_calls", POLICY)
        for count in range(1, limit + 1):
            # A failed call takes no row: the pass is counted, and the next
            # one starts again from the read.
            self.assertEqual(effects.due(rec, POLICY, T), effects.DEVELOPMENT_PR)
            out = tick(rec, now=T + timedelta(minutes=10 * count), effect_outcomes=failed(rec))
            rec = final(out, rec)
            self.assertEqual(rec["budget"]["github_calls"], count)
            self.assertEqual(kinds(out), [] if count < limit else ["record_pr_mismatch"])
        waiting = rec
        self.assertEqual((engine.state_key(waiting), waiting["pending_human_action"]["kind"]),
                         ("development.waiting_human", "development_pr_mismatch"))
        [event] = [e for k, e in out.staged if k == "events"]
        self.assertEqual(event["details"]["github_calls"], limit)
        self.assertIsNone(effects.due(waiting, POLICY, T))
        resumed = apply_command(waiting, commands.parse(
            f"/upstreaming resume contribution={CID} revision={waiting['revision']} "
            "reason=retry"), actor=OWNER, now=T.isoformat())
        self.assertTrue(resumed.accepted, resumed.reason)
        self.assertEqual(engine.state_key(resumed.record), "development.fix_needed")
        # The resume starts the count again, and the PR is due again.
        self.assertEqual(resumed.record["budget"]["github_calls"], 0)
        self.assertEqual(effects.due(resumed.record, POLICY, T), effects.DEVELOPMENT_PR)


class TestTheAutomaticResume(unittest.TestCase):
    def test_once_per_change_of_the_pipeline_code(self):
        rec = dict(live(), paused_at_commit=VERSION)
        self.assertEqual(kinds(tick(rec)), [])
        # The stop of another version, or of a human, is not resumed by the
        # same code twice.
        out = tick(rec, pipeline="b" * 64)
        self.assertEqual(kinds(out)[0], "resume_pause")
        human = dict(live(), paused_by="human")
        self.assertEqual(kinds(tick(human)), [])
        # Without a version nothing is resumed.
        self.assertEqual(kinds(tick(live(), pipeline=None)), [])

    def test_a_retry_that_fails_again_stops_at_the_new_version_and_does_not_loop(self):
        def broken(rec, *a, **k):
            raise RuntimeError("still broken")

        old, new = "a" * 64, "b" * 64
        first = dict(live(), paused_at_commit=old)
        second = dict(copy.deepcopy(first), contribution_id="sample-dev--widget/4")
        for names in (("c",), ("c", "d")):
            records = {"c": first, "d": second}
            snapshot = lambda: reconcile.Snapshot(
                {k: copy.deepcopy(records[k]) for k in names}, {}, {},
                {report()["evidence_id"]: report()})
            with mock.patch("reconcile._heal_invariant", broken), \
                    contextlib.redirect_stderr(io.StringIO()):
                out = reconcile.tick(None, snapshot(), policy=POLICY, now=T, publications=[],
                                     pressure=capacity.Pressure(ok=True), observe=False,
                                     pipeline=new)
                committed = {r["contribution_id"]: r for kind, r in out.staged
                             if kind == "contributions"}
                self.assertEqual(len(committed), len(names))
                self.assertTrue(all(r["paused"] and r["paused_at_commit"] == new
                                    for r in committed.values()), names)
                # The next tick, on the same code, resumes neither and stops nothing.
                again = reconcile.Snapshot(
                    {k: r for k, r in zip(names, committed.values())}, {}, {},
                    {report()["evidence_id"]: report()})
                out = reconcile.tick(None, again, policy=POLICY, now=T, publications=[],
                                     pressure=capacity.Pressure(ok=True), observe=False,
                                     pipeline=new)
                self.assertEqual(kinds(out), [], names)

    def test_a_human_pause_takes_the_stop_over(self):
        out = apply_command(live(), commands.parse(
            f"/upstreaming pause contribution={CID} revision=4 reason=hold"), actor=OWNER,
            now=T.isoformat())
        self.assertTrue(out.accepted, out.reason)
        self.assertEqual((out.record["paused_by"], out.record["paused_at_commit"]),
                         ("human", None))
        self.assertEqual(kinds(tick(out.record)), [])

    def test_the_check_refuses_a_variant_that_is_not_the_same_clear(self):
        from dataclasses import replace
        flag = lc.FLAGS["paused"]
        variant = flag.variants["resume_pause"]
        broken = replace(variant, effects=replace(variant.effects, revision="keep"))
        with mock.patch.dict(flag.variants, {"resume_pause": broken}):
            problems = lc.check_table(POLICY)
        self.assertIn("flag paused resume_pause (tick): a variant must have the effects of "
                      "resume_pause", problems)


class TestTheSpentWorkTotal(unittest.TestCase):
    """`development.fix_needed` with `task_total` spent and a head without a
    PR: the rows that open the PR need `task_total`, so the task loop takes
    `exhaust_task_total` and nothing is paused."""

    def spent(self):
        rec = dict(live(), activity="fix_needed", paused=False, paused_by=None,
                   paused_reason=None, paused_at=None)
        limit = lc.budget_limit("task_total", POLICY)
        rec["budget"] = dict(rec["budget"], attempts_used=limit)
        return rec

    def test_exhaust_task_total_is_taken_and_nothing_is_paused(self):
        rec = self.spent()
        self.assertEqual(engine.state_key(rec), "development.fix_needed")
        out = tick(rec)
        self.assertEqual(kinds(out), ["exhaust_task_total"])
        self.assertIsNone(out.report.get("processing_errors"))
        self.assertEqual(engine.state_key(final(out, rec)), "development.waiting_human")
        self.assertTrue([d for d in out.report["controller"]["deferred"]
                         if "task_total" in d["why"]])
        # Nothing is left to do in the next tick.
        again = tick(final(out, rec))
        self.assertEqual((kinds(again), again.report.get("processing_errors")), ([], None))

    def test_the_pr_is_not_opened_once_task_total_is_spent(self):
        spent = self.spent()
        self.assertEqual(effects.due(dict(spent, budget=live()["budget"]), POLICY, T),
                         effects.DEVELOPMENT_PR)
        self.assertIsNone(effects.due(spent, POLICY, T))
        # An outcome of a pass made before the count was spent leaves the
        # task loop its exhaustion row, and nothing is paused.
        out = tick(spent, now=T + timedelta(minutes=10), effect_outcomes=failed(spent))
        self.assertIsNone(out.report.get("processing_errors"))
        self.assertEqual(kinds(out), ["exhaust_task_total"])


class TestARestopThatFails(unittest.TestCase):
    def test_an_automatic_resume_that_fails_again_does_not_stop_the_tick(self):
        real = engine.try_apply_transition

        def bad(rec, verb, **kw):
            if verb == "resume_pause":
                return engine.Refused(engine.Refusal.TARGET_INVALID, verb, None, "simulated")
            return real(rec, verb, **kw)

        stopped = dict(live(), paused_at_commit="1" * 64)
        snap = reconcile.Snapshot({"a": stopped}, {}, {}, {report()["evidence_id"]: report()})
        with mock.patch("engine.try_apply_transition", bad), \
                contextlib.redirect_stderr(io.StringIO()):
            out = reconcile.tick(None, snap, policy=POLICY, now=T, publications=[],
                                 pressure=capacity.Pressure(ok=True), observe=False,
                                 pipeline="2" * 64)
        [error] = out.report["processing_errors"]
        self.assertTrue(error["decision"].startswith("not paused again"), error)


class TestAPauseHoldsTheEffect(unittest.TestCase):
    def paused(self):
        first = tick(live())
        rec = final(first, live())
        out = apply_command(rec, commands.parse(
            f"/upstreaming pause contribution={CID} revision={rec['revision']} reason=hold"),
            actor=OWNER, now=T.isoformat())
        self.assertTrue(out.accepted, out.reason)
        return rec, out.record

    def test_no_effect_is_made_or_folded_while_paused(self):
        before, rec = self.paused()
        self.assertEqual(effects.due(before, POLICY, T), effects.DEVELOPMENT_PR)
        self.assertIsNone(effects.due(rec, POLICY, T))
        self.assertEqual(effects.run(None, [rec], {}, POLICY, None, now=T), {})
        # An outcome of the pass that ran before the pause was folded, a
        # read-back or a failed call, is not folded for the paused record:
        # nothing is recorded and nothing is counted.
        for outcome in (opened(rec), failed(rec), opened(before), failed(before)):
            held = tick(rec, now=T + timedelta(minutes=10), effect_outcomes=outcome)
            self.assertEqual(held.staged, [])
            self.assertFalse(held.report["effects"][0]["folded"])
        self.assertEqual(tick(rec, now=T + timedelta(days=2)).staged, [])

    def test_the_pr_is_recorded_after_the_resume(self):
        _before, rec = self.paused()
        resumed = apply_command(rec, commands.parse(
            f"/upstreaming resume contribution={CID} revision={rec['revision']} reason=go"),
            actor=OWNER, now=T.isoformat())
        self.assertTrue(resumed.accepted, resumed.reason)
        rec = resumed.record
        self.assertEqual(effects.due(rec, POLICY, T), effects.DEVELOPMENT_PR)
        out = tick(rec, now=T + timedelta(minutes=5), effect_outcomes=opened(rec, 9))
        self.assertEqual(kinds(out), ["open_development_pr"])
        self.assertEqual(final(out, rec)["fork"]["pr_number"], 9)


class TestTheHealAlert(unittest.TestCase):
    def alerts(self, out):
        return [a["alert"] for a in out.report["controller"]["alerts"]
                if a["alert"].startswith("invariant violation")]

    def test_a_human_pause_is_not_alerted_in_every_tick(self):
        rec = dict(live(), paused_by="human")
        out = tick(rec)
        self.assertEqual(self.alerts(out), [])
        self.assertEqual(len(out.report["invariant_violations"]), 1)

    def test_the_alert_is_not_made_again_once_a_call_was_counted(self):
        start = dict(live(), paused_by="controller", paused=False, paused_reason=None,
                     paused_at=None)
        first = tick(start)
        [alert] = self.alerts(first)
        self.assertIn(f"healing: the controller opens the development PR of {HEAD}", alert)
        rec = final(first, start)
        counted = final(tick(rec, now=T + timedelta(minutes=10), effect_outcomes=failed(rec)), rec)
        self.assertEqual(counted["budget"]["github_calls"], 1)
        third = tick(counted, now=T + timedelta(minutes=20))
        self.assertEqual(self.alerts(third), [])
        self.assertEqual(len(third.report["invariant_violations"]), 1)


if __name__ == "__main__":
    unittest.main()
