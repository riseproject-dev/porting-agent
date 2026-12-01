# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""A wait for a human is left only by the rows the table lists for it.

Multi-tick loops through ``reconcile.tick``: the development human wait that
``exhaust_task_total`` and ``exhaust_recovery`` enter stays as it is
under failing, pending, and passing CI, posts nothing again, and is left by
``resume_development``, ``park_contribution``, or ``refresh_planning``.
"""

from __future__ import annotations

import contextlib
import copy
import io
import unittest
from datetime import datetime, timedelta
from unittest import mock

import capacity
import engine
import lifecycle
import observe_ci
import reconcile
import schemas
import state
import tasks
from tests import helpers
from tests.helpers import NOW, OWNER, SHA_A, ci_record, contribution, policy
from tests.test_late_results import ci_snapshot

P = policy()
T0 = datetime.fromisoformat("2026-11-23T09:00:00+00:00")
FAILING = "Build - ubuntu-24.04-riscv (riscv64)"


class World:
    """One contribution ticked again and again with the staged records
    folded back into its snapshot."""

    def __init__(self, record: dict, evidence: dict | None = None):
        self.snap = reconcile.Snapshot({"c": record}, {}, {}, {}, dict(evidence or {}))
        self.n = 0
        self.comment_id = 900

    @property
    def rec(self) -> dict:
        return self.snap.contributions["c"]

    def command(self, body: str) -> dict:
        self.comment_id += 1
        return {"issue_number": self.rec["tracking_issue"]["number"],
                "comment": {"id": self.comment_id, "body": body, "user": dict(OWNER)}}

    def tick(self, verdict: str = "failed", *, comments=(), queue_works=None, runs=None):
        now = T0 + timedelta(minutes=10 * self.n)
        self.n += 1
        head = self.rec["fork"]["head_sha"]
        with mock.patch("observe_ci.collect.branch_head", return_value={"head": head}), \
                mock.patch("observe_ci.collect.development_review_feedback", return_value=None), \
                mock.patch("observe_ci.collect.ci_snapshot",
                           return_value=ci_snapshot(head, verdict)), \
                contextlib.redirect_stderr(io.StringIO()):
            out = reconcile.tick(helpers.NoReadApi(), copy.deepcopy(self.snap), policy=P, now=now,
                                 publications=[], comments=list(comments), issues=[],
                                 pressure=capacity.Pressure(ok=True),
                                 dispatcher_runs=runs if runs is not None else [],
                                 queue_works=queue_works if queue_works is not None else {},
                                 work_results=helpers.completed_results(queue_works))
        assert out.failures == [], out.failures
        events = []
        for kind, record in out.staged:
            if kind == "contributions":
                schemas.validate("contribution", record)
                self.snap.contributions["c"] = record
            elif kind == "evidence":
                self.snap.evidence[record["evidence_id"]] = record
            elif kind == "events":
                events.append(record)
        submitted = [e for e in out.report.get("requested_effects", [])
                     if e.get("type") == "submit_task"]
        return events, submitted


def failing_record(**fields) -> tuple[dict, dict]:
    record = contribution(activity="fix_needed", last_ci_evidence_id="ci-0",
                          plan_evidence_id="plan-1", scope_paths=["a"],
                          scope_coverage_complete=True, **fields)
    return record, {"ci-0": ci_record("ci-0", SHA_A, failing=FAILING)}


def wait_from_task_total() -> World:
    """``exhaust_task_total`` from ``development.fix_needed``."""
    record, evidence = failing_record()
    record["budget"]["attempts_used"] = lifecycle.budget_limit("task_total", P)
    world = World(record, evidence)
    events, _ = world.tick()
    assert [e["kind"] for e in events] == ["exhaust_task_total"], events
    return world


def wait_from_task_recovery() -> World:
    """``exhaust_recovery`` after the task graph ended without a Result
    on every attempt ``task_recovery`` allows."""
    record, evidence = failing_record()
    world = World(record, evidence)
    runs = [{"id": 1, "status": "completed", "created_at": "2026-12-30T00:00:00Z"}]
    for _ in range(lifecycle.budget_limit("task_recovery", P) + 2):
        aw = world.rec.get("active_task")
        queue = {tasks.graph_id(aw["dedupe_key"]): "completed"} if aw else {}
        events, _ = world.tick(queue_works=queue, runs=runs)
        if engine.state_key(world.rec) == "development.waiting_human":
            assert "exhaust_recovery" in [e["kind"] for e in events], events
            return world
    raise AssertionError(f"never exhausted: {engine.state_key(world.rec)}")


WAITS = {"exhaust_task_total": wait_from_task_total,
         "exhaust_recovery": wait_from_task_recovery}


class TestDevelopmentHumanWaitIsStable(unittest.TestCase):
    def test_observation_never_leaves_the_wait(self):
        for verb, enter in WAITS.items():
            for verdict in ("failed", "pending", "passed"):
                with self.subTest(entered_by=verb, ci=verdict):
                    world = enter()
                    held = copy.deepcopy(world.rec)
                    for _ in range(6):
                        events, submitted = world.tick(verdict)
                        self.assertEqual((events, submitted), ([], []))
                    # Nothing about the record changed: state, revision,
                    # pending action, head, CI evidence, and budgets.
                    self.assertEqual(world.rec, held)

    def test_the_wait_is_left_by_its_rows_only(self):
        for verb, enter in WAITS.items():
            exits = {
                "resume": ("/upstreaming resume revision={r} reason=fixed", "resume_development",
                           {"development.fix_needed", "development.agent_running"}),
                "park": ("/upstreaming park reason=done", "park_contribution", {"parked.idle"}),
                "refresh": ("/upstreaming refresh revision={r} reason=again",
                            "refresh_planning",
                            # `task_total` is not started again by a refresh: once
                            # it is spent, the planning takes `exhaust_task_total`.
                            {"queued.idle", "planning.idle", "planning.agent_running",
                             "planning.waiting_human"}),
            }
            for name, (body, row, targets) in exits.items():
                with self.subTest(entered_by=verb, command=name):
                    world = enter()
                    world.tick("failed")
                    events, _ = world.tick(
                        "failed", comments=[world.command(body.format(r=world.rec["revision"]))])
                    self.assertIn(row, [e["kind"] for e in events])
                    self.assertIn(engine.state_key(world.rec), targets)

    def test_resume_starts_the_counter_and_requests_fresh_task(self):
        world = wait_from_task_total()
        events, submitted = world.tick(
            "failed", comments=[world.command(
                f"/upstreaming resume revision={world.rec['revision']} reason=go")])
        kinds = [e["kind"] for e in events]
        self.assertIn("resume_development", kinds)
        self.assertIn("request_repair", kinds)
        self.assertEqual(len(submitted), 1)
        self.assertEqual(world.rec["active_task"]["attempt"], 1)
        self.assertEqual(world.rec["budget"]["attempts_used"], 1)


class TestLegacyWritersKeepTheWait(unittest.TestCase):
    def record(self, **fields):
        record, _ = failing_record()
        record.update({"activity": "waiting_human",
                       "pending_human_action": {"kind": "task_failed",
                                                "requested_at": record["updated_at"],
                                                "reminded_at": None, "escalated_at": None,
                                                "counter": "task_recovery"}, **fields})
        return record

    def test_a_write_beside_a_row_cannot_leave_a_wait_of_the_table(self):
        record = self.record()
        for write in engine.BESIDE_ROW:
            with self.subTest(write=write), self.assertRaises(lifecycle.TransitionError):
                engine.record_beside(record, write, now=NOW, activity="waiting_ci")

    def test_every_wait_without_an_observation_row_is_not_observed(self):
        for key, spec in lifecycle.LIFECYCLE.items():
            if spec.kind not in lifecycle.REMINDER_KINDS:
                continue
            phase, activity = key.split(".")
            record = self.record(phase=phase, activity=activity)
            observed = any(e.transition.trigger == lifecycle.Trigger.OBSERVATION
                           and e.verb != "withdraw_deleted_issue"
                           for e in lifecycle.state_edges(key))
            with self.subTest(state=key):
                self.assertTrue(engine.waits_for_human(record))
                self.assertEqual(observe_ci.human_wait_without_observation(record), not observed)

    def test_a_human_wait_always_names_its_pending_action(self):
        # Every row into a human wait sets the pending action and none clears
        # it there (`lifecycle check`); `state validate` refuses the shape.
        waits = [k for k, s in lifecycle.LIFECYCLE.items() if s.kind == "human_wait"]
        self.assertTrue(waits)
        for key in waits:
            phase, activity = key.split(".")
            with self.subTest(state=key):
                named = self.record(phase=phase, activity=activity)
                if phase != "handoff":
                    self.assertIsNone(engine.state_problem(named))
                for pending in (None, {}, {**named["pending_human_action"], "kind": ""}):
                    bare = self.record(phase=phase, activity=activity,
                                       pending_human_action=pending)
                    self.assertEqual(engine.state_problem(bare),
                                     f"{key} is a human wait without a pending action")
        bare = self.record(pending_human_action=None)
        problems = state.check_blob(state.record_path("contributions", bare),
                                    state.canonical_json(bare).encode(), P)
        self.assertTrue(any("human wait without a pending action" in p for p in problems),
                        problems)
        named = self.record()
        self.assertEqual(state.check_blob(state.record_path("contributions", named),
                                          state.canonical_json(named).encode(), P), [])
        for key, spec in lifecycle.LIFECYCLE.items():
            phase, activity = key.split(".")
            with self.subTest(wait=key):
                self.assertEqual(engine.waits_for_human(self.record(phase=phase,
                                                                    activity=activity)),
                                 spec.kind in lifecycle.REMINDER_KINDS)

    def test_review_feedback_and_a_new_head_are_not_folded_in_the_wait(self):
        from tests.test_late_results import FEEDBACK
        record = self.record()
        world = World(record, {"ci-0": ci_record("ci-0", SHA_A, failing=FAILING)})
        with mock.patch("observe_ci.collect.branch_head", return_value={"head": "f" * 40}), \
                mock.patch("observe_ci.collect.development_review_feedback",
                           return_value=FEEDBACK), \
                mock.patch("observe_ci.collect.ci_snapshot",
                           return_value=ci_snapshot("f" * 40, "passed")):
            obs = observe_ci.observe(object(), contributions={"c": record}, operations={},
                                     contracts={}, policy=P, now=record["updated_at"],
                                     evidence=world.snap.evidence)
        self.assertEqual(obs.staged, [])
        self.assertIn("waits for a human", obs.report[0]["note"])

    def test_a_held_proposal_is_not_published_from_the_wait(self):
        record = self.record(proposal_artifact={
            "work_id": "w", "claim_id": "c", "artifact_id": 5, "name": "n",
            "digest": "sha256:" + "0" * 64, "run_id": "555", "result_commit": "d" * 40,
            "outcome": "proposal"})
        world = World(record, {"ci-0": ci_record("ci-0", SHA_A, failing=FAILING)})
        for verdict in ("passed", "failed"):
            events, submitted = world.tick(verdict)
            self.assertEqual((events, submitted), ([], []))
        self.assertEqual(world.rec, record)

    def test_a_result_in_the_wait_is_late(self):
        record = self.record()
        record["active_task"] = {
            "dedupe_key": tasks.task_key(record["contribution_id"], 0, record["revision"],
                                        "development_repair"),
            "task": "development_repair", "generation": 0, "revision": record["revision"],
            "attempt": 1, "requested_at": record["updated_at"],
            "deadline_at": "2026-11-30T00:00:00+00:00", "dispatched_run_id": None,
            "reason_ids": [], "feedback_evidence_ids": []}
        aw = record["active_task"]
        pub = {"status": "published", "worker_run_id": "5",
               "task": {"contribution_id": record["contribution_id"], "revision": aw["revision"],
                        "generation": 0, "dedupe_key": aw["dedupe_key"],
                        "task": aw["task"]}}
        self.assertIn("waits for a human", reconcile.result_mismatch(record, pub))


if __name__ == "__main__":
    unittest.main()
