# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""CI that never starts on a development PR goes to a human.

`linka-cloud--d2vm/7` waited silently in `development.waiting_ci` from
2026-11-30T20:14: its development PR targeted `riscv64-linka-cloud-base`
and its `ci.yaml` runs on `pull_request` into `main` only, so no run ever
existed for the head. `baseplate-admin--resvg-py/54` waited the same way
with its `CI.yaml` disabled. Once no workflow run exists for the head
``lifecycle.HEAD_CI_START_HOURS`` hours after the record last changed,
`require_head_ci` asks a human with the workflows of the fork, the ones the
pipeline disables and why, and the trigger filters that skip the base.
Before that, a head with no run after ``effects.CI_BOOTSTRAP_MINUTES``
gets one CI bootstrap of its development PR, which the controller makes
itself in its effects pass."""

from __future__ import annotations

import base64
import unittest
from datetime import timedelta
from pathlib import Path

from pipeline import collect, commands, effects, engine, lifecycle, status_ledger
from tests import helpers
from tests.test_development_table import T, final, kinds, record, tick

HEAD = "de00de784a862929ac137c0187118d8473032d04"
D2VM_CI = ("name: Tests and Build\non:\n  push:\n    tags: [ 'v*' ]\n  pull_request:\n"
           "    branches: [ main ]\njobs:\n  tests: {runs-on: ubuntu-latest, steps: []}\n")
RESVG_CI = (Path(__file__).parent / "fixtures/workflows/resvg-py-CI.yaml").read_text()
OPEN = helpers.policy(read_only=False)


class ForkApi(helpers.NoReadApi):
    """The workflows of the fork at the head, and their Actions states."""

    def __init__(self, files: dict[str, str], states: dict[str, str]):
        super().__init__()
        self.files, self.states = files, states

    def paginate_all(self, path, **kwargs):
        if path.endswith("/actions/workflows?per_page=100"):
            return self.get(path)[kwargs["key"]]
        return super().paginate_all(path, **kwargs)

    def get(self, path):
        if "/contents/.github/workflows?ref=" in path:
            return [{"type": "file", "name": n, "path": f".github/workflows/{n}"}
                    for n in self.files]
        if "/contents/.github/workflows/" in path:
            name = path.split("?", 1)[0].rsplit("/", 1)[1]
            return {"type": "file", "encoding": "base64",
                    "content": base64.b64encode(self.files[name].encode()).decode()}
        if path.endswith("/actions/workflows?per_page=100"):
            return {"total_count": len(self.states),
                    "workflows": [{"path": f".github/workflows/{n}", "state": s}
                                  for n, s in self.states.items()]}
        return super().get(path)


def waiting(base_ref="riscv64-linka-cloud-base", hours=3):
    rec = record(updated_at=(T - timedelta(hours=hours)).isoformat())
    rec["fork"].update(head_sha=HEAD, pr_number=1)
    rec["upstream"]["base_ref"] = base_ref
    return rec


def no_runs():
    return collect.CiSnapshot(repository={"id": 2, "full_name": "riseproject-upstreaming/proj"},
                              head_sha=HEAD, runs=[], jobs_by_run={}, artifacts_by_run={})


class TestTheSilentWait(unittest.TestCase):
    def test_a_filter_that_skips_the_base_goes_to_a_human_after_the_wait(self):
        rec = waiting()
        api = ForkApi({"ci.yaml": D2VM_CI}, {"ci.yaml": "active"})
        out = tick(rec, head=HEAD, ci=no_runs(), api=api)
        self.assertEqual(kinds(out), ["require_head_ci"])
        after = final(out, rec)
        self.assertEqual((engine.state_key(after), after["pending_human_action"]["kind"]),
                         ("development.waiting_human", lifecycle.HEAD_CI_MISSING_ACTION))
        event = next(e for kind, e in out.staged if kind == "events")
        self.assertEqual(event["details"]["silent_hours"], lifecycle.HEAD_CI_START_HOURS)
        self.assertEqual(event["details"]["workflows"], [{
            "path": ".github/workflows/ci.yaml", "state": "active",
            "trigger": "pull_request branches main skip riscv64-linka-cloud-base"}])
        what, action, bullets, _command = status_ledger._entry(event, after)
        self.assertEqual(what, "No CI ran on the development PR in 2 hours.")
        self.assertIn("/upstreaming resume", action)
        self.assertEqual(bullets, [
            "Workflows: `ci.yaml` active.",
            "Filters that skip the base `riscv64-linka-cloud-base`: `ci.yaml`: pull_request "
            "branches main skip riscv64-linka-cloud-base."])

    def test_a_disabled_workflow_is_named_with_why(self):
        unsafe = RESVG_CI.replace("permissions:\n  contents: read\n", "permissions: write-all\n")
        api = ForkApi({"CI.yaml": unsafe}, {"CI.yaml": "disabled_manually"})
        rec = waiting(base_ref="master")
        out = tick(rec, head=HEAD, ci=no_runs(), api=api)
        event = next(e for kind, e in out.staged if kind == "events")
        _what, _action, bullets, _ = status_ledger._entry(event, final(out, rec))
        self.assertTrue(bullets[0].startswith("Workflows: `CI.yaml` disabled: job "), bullets)
        self.assertEqual(bullets[1], "No trigger filter skips the base `master`.")

    def test_the_wait_is_counted_from_the_last_change(self):
        api = ForkApi({"ci.yaml": D2VM_CI}, {"ci.yaml": "active"})
        out = tick(waiting(hours=0.25), head=HEAD, ci=no_runs(), api=api)
        self.assertEqual(kinds(out), [])
        # A run in progress keeps the wait.
        rec = waiting()
        snap = no_runs()
        snap.runs.append({"id": 9, "head_sha": HEAD, "run_attempt": 1, "status": "in_progress",
                          "conclusion": None, "workflow_id": 1, "event": "pull_request",
                          "path": ".github/workflows/ci.yaml"})
        self.assertEqual(kinds(tick(rec, head=HEAD, ci=snap, api=api)), [])

    def test_a_silent_head_is_bootstrapped_before_a_human_is_asked(self):
        """`linka-cloud--d2vm/7` again: the worker pushed d4101f7 to its PR
        into `main`, `ci.yaml` was active and matched, and GitHub started no
        run. After ``effects.CI_BOOTSTRAP_MINUTES`` the effects pass of the
        controller closes and reopens the PR, once for the head, before the
        human wait; the tick itself takes no row for the silent head."""
        api = ForkApi({"ci.yaml": D2VM_CI}, {"ci.yaml": "active"})
        rec = waiting(base_ref="main", hours=1)
        out = tick(rec, head=HEAD, ci=no_runs(), api=api)
        self.assertEqual(kinds(out), [])
        [entry] = out.report["observation"]
        self.assertEqual(entry["ci_silent_head"], HEAD)
        # The pass of the next run starts CI on the head.
        self.assertTrue(effects.bootstrap_due(rec, T))
        self.assertEqual(effects.due(rec, OPEN, T), effects.CI_BOOTSTRAP)
        early = waiting(base_ref="main", hours=(effects.CI_BOOTSTRAP_MINUTES - 1) / 60)
        self.assertFalse(effects.bootstrap_due(early, T))
        # Once per head: a head CI was started on waits for a run, then for
        # a human.
        started = dict(rec, ci_bootstrap_head=HEAD)
        self.assertFalse(effects.bootstrap_due(started, T))
        self.assertIsNone(effects.due(started, OPEN, T))
        late = dict(waiting(base_ref="main"), ci_bootstrap_head=HEAD)
        self.assertEqual(kinds(tick(late, head=HEAD, ci=no_runs(), api=api)),
                         ["require_head_ci"])

    def test_a_resume_starts_ci_on_the_head_once_more(self):
        """`g-research--ahocorasick_rs/64`: the one bootstrap of the head ran
        while the fork's `main.yml` was disabled, so CI never started. The
        resume a person posts once the cause is fixed clears
        `ci_bootstrap_head`: the next pass configures the inherited
        workflows again and reopens the PR."""
        api = ForkApi({"ci.yaml": D2VM_CI}, {"ci.yaml": "active"})
        rec = dict(waiting(base_ref="main"), ci_bootstrap_head=HEAD)
        after = final(tick(rec, head=HEAD, ci=no_runs(), api=api), rec)
        self.assertEqual(after["pending_human_action"]["kind"], lifecycle.HEAD_CI_MISSING_ACTION)
        resumed = helpers.apply_command(after, commands.parse(
            f"/upstreaming resume revision={after['revision']} reason=enabled"), policy_=OPEN)
        self.assertEqual(resumed.event["kind"], "resume_ci")
        self.assertIsNone(resumed.record.get("ci_bootstrap_head"))
        self.assertEqual(engine.state_key(resumed.record), "development.waiting_ci")
        later = T + timedelta(minutes=effects.CI_BOOTSTRAP_MINUTES)
        self.assertTrue(effects.bootstrap_due(dict(resumed.record, updated_at=T.isoformat()),
                                              later))

    def test_unreadable_workflows_still_ask_a_human(self):
        out = tick(waiting(), head=HEAD, ci=no_runs())
        event = next(e for kind, e in out.staged if kind == "events")
        self.assertEqual(event["details"]["workflows"], [])
        _what, _action, bullets, _ = status_ledger._entry(event, final(out, waiting()))
        self.assertEqual(bullets[0], "The workflows of the fork could not be read.")


if __name__ == "__main__":
    unittest.main()
