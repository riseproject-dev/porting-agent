# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The task identity (generation, revision, task id) and the budgets of a task.

A Result is folded only when the generation, the revision, and the task id it
carries back match the record; every other Result takes
``record_late_effect``. A task is allocated by the rows of the table, which
charge its budgets once, and an exhausted budget takes the exhaustion row
that names it, so the resume starts exactly that counter again.
"""

from __future__ import annotations

import copy
import subprocess
import unittest
from datetime import datetime, timedelta
from pathlib import Path

import capacity
import ci_evidence
import commands
import controller
import engine
import isolation
import lifecycle as lc
import reconcile
import schemas
import state
import tasks
from tests.helpers import (
    NOW,
    SHA_A,
    SHA_B,
    SHA_C,
    apply_command,
    ci_record,
    contribution,
    policy,
    take,
    task_node,
)
from tests.test_engine import scenario
from tests.test_late_results import UPSTREAM_PR, events, final, publication, tick

T = datetime.fromisoformat("2026-11-23T09:00:00+00:00")
POLICY = policy()


def requested(record, task="development_repair"):
    """``record`` holding a task allocated at its generation and revision."""
    generation, revision = record["generation"], record["revision"]
    return dict(record, activity="agent_running", active_task={
        "dedupe_key": tasks.task_key(record["contribution_id"], generation, revision, task),
        "task": task, "generation": generation, "revision": revision, "attempt": 1,
        "requested_at": NOW, "deadline_at": "2026-11-24T09:00:00+00:00",
        "launched_at": None, "reason_ids": [], "feedback_evidence_ids": []})


def result(record, name="published", **task):
    """A Result of the task ``record`` holds, with ``task`` overriding its
    payload: ``published`` is a push the branch shows."""
    pub = publication(record, name)
    if name == "published":
        pub = dict(publication(record, "pushed"), head=SHA_A, branch_head=SHA_A)
    pub["task"].update(task)
    return pub


def select(record, *, evidence=None, now=T, slots=1, provisioned=False):
    """One controller tick on ``record``; with ``provisioned``, the tick has
    the outcome of a provisioning pass that created the fork, read back."""
    provisions = {record["contribution_id"]: provision(record)} if provisioned else {}
    res = controller.tick(contributions={"c": record}, consumed={}, projects={},
                          policy=policy(concurrency=dict(POLICY["concurrency"],
                                                         coding_workers=slots)),
                          inputs=controller.Inputs(now=now, pressure=capacity.Pressure(ok=True),
                                                   provisions=provisions),
                          evidence=evidence or {})
    staged = [r for kind, r in res.staged if kind == "contributions"]
    return res, (staged[-1] if staged else record)


def provision(record):
    """The outcome of a pass that provisioned the fork of ``record``, with the
    reconciler's own read of the fork and its development branch."""
    upstream = record["upstream"]
    return {"contribution_id": record["contribution_id"], "revision": record["revision"],
            "base_sha": upstream["base_sha"], "status": "provisioned", "failure": None,
            "run_id": "91",
            "read": {"repository_id": 2, "name": "riseproject-upstreaming/proj",
                     "parent_id": upstream["repository_id"], "head_sha": upstream["base_sha"]}}


def kinds(res):
    return [e["kind"] for kind, e in res.staged if kind == "events"]


class TestLateResultMatrix(unittest.TestCase):
    """Generation, revision, and task id: all three must match."""

    def record(self, generation=1, revision=5):
        return requested(contribution(generation=generation, revision=revision,
                                      plan_evidence_id="plan-1"))

    def test_only_the_exact_identity_is_folded(self):
        record = self.record()
        key = record["active_task"]["dedupe_key"]
        other_key = tasks.task_key(record["contribution_id"], 1, 5, "development_patch")
        cases = {
            "exact": ({}, None),
            "older generation": ({"generation": 0}, "late Result of generation 0, current is 1"),
            "later generation": ({"generation": 2}, "late Result of generation 2, current is 1"),
            "older revision": ({"revision": 4}, "late Result of revision 4, current is 5"),
            "later revision": ({"revision": 6}, "late Result of revision 6, current is 5"),
            "another task": ({"dedupe_key": other_key},
                           "late Result without matching a requested task"),
            "no task id": ({"dedupe_key": None}, "late Result: its task names no task identity"),
        }
        for name, (task, why) in cases.items():
            for status in ("published", "rejected_validation", "no_change", "worker_blocked"):
                with self.subTest(case=name, status=status):
                    pub = result(record, status, **task)
                    if task.get("dedupe_key", key) is None:
                        del pub["task"]["dedupe_key"]
                    self.assertEqual(reconcile.result_mismatch(record, pub), why)
                    output = tick(record, [pub], capacity_ok=False)
                    after = final(output, record)
                    if why is None:
                        self.assertNotIn("record_late_effect", [e["kind"] for e in events(output)])
                        # A `no_change` without the receipt of its rerun is
                        # not usable: a fresh graph of the task.
                        self.assertEqual(after["active_task"] is None, status != "no_change")
                        continue
                    self.assertEqual([e["kind"] for e in events(output)], ["record_late_effect"])
                    late = events(output)[0]["details"]
                    self.assertEqual(late["why"], why)
                    self.assertEqual(dict(after, processed_results=[]),
                                     dict(record, processed_results=[]))

    def test_a_payload_without_the_identity_names_no_task(self):
        """Only an integer generation and a string task id name a task
        identity; every other payload, also one that names neither, names
        none, and its Result is late in every generation."""
        bare = {"contribution_id": "example--proj/12", "revision": 5}
        self.assertEqual(tasks.task_identity(dict(bare, generation=0, dedupe_key="k")), (0, "k"))
        for task in (bare, dict(bare, generation=0), dict(bare, dedupe_key="k"),
                     dict(bare, generation=True, dedupe_key="k"),
                     dict(bare, generation="0", dedupe_key="k"),
                     dict(bare, generation=0, dedupe_key=7),
                     dict(bare, generation=0, dedupe_key=None)):
            with self.subTest(task=task):
                self.assertEqual(tasks.task_identity(task), (None, None))
        for generation in (0, 1):
            with self.subTest(generation=generation):
                record = self.record(generation=generation, revision=5)
                pub = dict(publication(record, "published"), task=dict(bare))
                self.assertEqual(reconcile.result_mismatch(record, pub),
                                 "late Result: its task names no task identity")
                output = tick(record, [pub], capacity_ok=False)
                self.assertEqual([e["kind"] for e in events(output)], ["record_late_effect"])
                late = events(output)[0]["details"]
                self.assertEqual((late["task_generation"], late["task_work"]), (None, None))
                after = final(output, record)
                self.assertEqual(dict(after, processed_results=[]),
                                 dict(record, processed_results=[]))
                self.assertEqual(after["processed_results"], [999])

    def test_every_payload_carries_the_identity(self):
        """Every task the controller launches names its generation and a task
        id, and the pending feedback ids it answers."""
        kinds = sorted(tasks.WRITE_TASKS) + list(tasks.SUBMISSION_TASKS) + ["planning"]
        for task in kinds:
            for generation in (0, 2):
                with self.subTest(task=task, generation=generation):
                    record = requested(contribution(generation=generation, revision=5), task)
                    payload = task_node(tasks.request_from_active(record), record,
                                        allowed_paths=["a"])["payload"]
                    for name in ("generation", "dedupe_key", "feedback_evidence_ids"):
                        self.assertIn(name, payload)
                    self.assertEqual(tasks.task_identity(payload),
                                     (generation, record["active_task"]["dedupe_key"]))

    def test_task_of_no_or_another_generation_is_not_dispatched(self):
        record = self.record(generation=1, revision=5)
        self.assertIsNotNone(tasks.request_from_active(record))
        for generation in (None, 0, 2, "1"):
            with self.subTest(generation=generation):
                other = copy.deepcopy(record)
                if generation is None:
                    del other["active_task"]["generation"]
                else:
                    other["active_task"]["generation"] = generation
                self.assertIsNone(tasks.request_from_active(other))
        # The field migration carries a task recorded without a generation as
        # generation 0: it is then dispatched in generation 0 only.
        for generation in (0, 1):
            with self.subTest(migrated=generation):
                old = copy.deepcopy(self.record(generation=generation, revision=5))
                del old["active_task"]["generation"]
                migrated, _event = state.migrate_record_fields(old, now=NOW)
                self.assertEqual(migrated["active_task"]["generation"], 0)
                self.assertEqual(tasks.request_from_active(migrated) is not None,
                                 generation == 0)

    def test_task_left_by_a_result_without_identity_is_retried_then_waits(self):
        """The task an identity-less Result leaves requested is without a
        usable Result once its run completed: it takes
        ``allocate_task_retry`` within ``failed_tasks``, then
        ``exhaust_failed_tasks`` to the human wait of the phase."""
        record = self.record(generation=0, revision=5)
        pub = dict(publication(record, "published"),
                   task={"contribution_id": record["contribution_id"], "revision": 5})
        after = final(tick(record, [pub], capacity_ok=False), record)
        self.assertEqual(after["active_task"], record["active_task"])
        graph = after["active_task"]["dedupe_key"]
        after = dict(after, active_task=dict(after["active_task"], launched_at=NOW))
        runs = [{"id": "1", "name": graph, "status": "completed", "created_at": NOW}]
        staged, _ = reconcile.task_run_recovery(
            {"c": copy.deepcopy(after)}, runs=runs, readings={}, now=T,
            policy=POLICY, collected=frozenset({graph}))
        self.assertEqual([e["kind"] for kind, e in staged if kind == "events"],
                         ["allocate_task_retry"])
        retried = [r for kind, r in staged if kind == "contributions"][-1]
        self.assertNotEqual(retried["active_task"]["dedupe_key"],
                            after["active_task"]["dedupe_key"])
        # `failed_tasks` counts the tasks in a row that failed, `task_total`
        # the tasks of the contribution: each is charged once.
        self.assertEqual(retried["active_task"]["attempt"], after["active_task"]["attempt"] + 1)
        self.assertEqual(retried["budget"]["failed_tasks"],
                         after["budget"]["failed_tasks"] + 1)
        self.assertEqual(retried["budget"]["attempts_used"],
                         after["budget"]["attempts_used"] + 1)
        # The failure that reaches the limit gets no fresh task.
        exhausted = copy.deepcopy(after)
        exhausted["budget"]["failed_tasks"] = lc.budget_limit("failed_tasks", POLICY) - 1
        staged, _ = reconcile.task_run_recovery(
            {"c": exhausted}, runs=runs, readings={}, now=T,
            policy=POLICY, collected=frozenset({graph}))
        self.assertEqual([e["kind"] for kind, e in staged if kind == "events"],
                         ["exhaust_failed_tasks"])
        waiting = [r for kind, r in staged if kind == "contributions"][-1]
        self.assertEqual(engine.state_key(waiting), "development.waiting_human")
        self.assertEqual(waiting["budget"]["failed_tasks"],
                         lc.budget_limit("failed_tasks", POLICY))

    def test_no_pre_identity_reading_is_left(self):
        self.assertFalse(hasattr(tasks, "work_generation"))
        root = Path(__file__).resolve().parents[1]
        tracked = subprocess.run(["git", "ls-files", "*.py"], cwd=root, capture_output=True,
                                 text=True, check=True).stdout.split()
        phrases = ("before the task identity " + "carried", "before the identity " + "carried")
        for name in tracked:
            text = (root / name).read_text(encoding="utf-8")
            for phrase in phrases:
                with self.subTest(file=name, phrase=phrase):
                    self.assertNotIn(phrase, text)

    def test_an_older_artifact_of_the_same_task_is_late_once_the_newest_is_folded(self):
        record = self.record()
        newest = dict(result(record, "published"), publication_artifact_id=1001)
        older = dict(result(record, "infra_error"), publication_artifact_id=1000)
        output = tick(record, [older, newest], capacity_ok=False)
        self.assertEqual(final(output, record)["activity"], "waiting_ci")
        late = [e for e in events(output) if e["kind"] == "record_late_effect"]
        self.assertEqual([e["details"]["why"] for e in late], ["superseded publication artifact"])
        self.assertEqual(sorted(final(output, record)["processed_results"]), [1000, 1001])
        again = tick(final(output, record), [older, newest], capacity_ok=False)
        self.assertEqual(events(again), [])

    def test_the_publisher_checks_the_identity(self):
        record = self.record()
        key = record["active_task"]["dedupe_key"]
        check = dict(expected_revision=5, expected_head=SHA_A, observed_head=SHA_A,
                     ref="riscv64-dev", repository="riseproject-upstreaming/proj")
        self.assertIsNone(lc.publication_check(record, expected_generation=1, task_key=key, **check))
        self.assertEqual(lc.publication_check(record, expected_generation=0, task_key=key, **check),
                         "work generation changed")
        self.assertEqual(lc.publication_check(record, expected_generation=1, task_key="other",
                                              **check), "the requested task is another task")
        self.assertEqual(lc.publication_check(dict(record, active_task=None), expected_generation=1,
                                              task_key=key, **check),
                         "no requested task")
        self.assertEqual(lc.publication_check(dict(record, revision=6), expected_generation=1,
                                              task_key=key, **check), "work revision changed")

    def test_a_changed_head_waits_for_the_requested_task(self):
        record = self.record()
        output = tick(record, observe=True, head=SHA_B)
        after = final(output, record)
        self.assertEqual((after["revision"], after["fork"]["head_sha"]), (5, SHA_A))
        # `development.agent_running` has no observation row.
        self.assertEqual(output.report["observation"][0]["note"],
                         "development.agent_running has no observation row")
        # The Result of that task is then folded at its revision.
        folded = final(tick(record, [result(record, "published")], capacity_ok=False), record)
        self.assertEqual(folded["activity"], "waiting_ci")
        observed = final(tick(folded, observe=True, head=SHA_B), folded)
        self.assertEqual((observed["revision"], observed["fork"]["head_sha"]), (6, SHA_B))


class TestAllocation(unittest.TestCase):
    """A task is allocated by the table's rows; each allocation charges once."""

    def test_provisioning_begins_in_a_commit_of_its_own(self):
        record = contribution(phase="queued", activity="idle", fork=None)
        res, begun = select(record)
        self.assertEqual(kinds(res), ["begin_provisioning"])
        self.assertEqual(engine.state_key(begun), "queued.provisioning")
        self.assertIsNone(begun["fork"])
        self.assertIsNone(begun["active_task"])
        self.assertEqual(begun["budget"]["attempts_used"], 0)
        self.assertEqual(res.requested_effects, [])
        # Without the outcome of a provisioning pass nothing moves.
        res, same = select(begun)
        self.assertEqual((kinds(res), same), ([], begun))
        # The fork read back begins planning, and the task is allocated from
        # `planning.idle` when a worker slot is free.
        res, after = select(begun, provisioned=True)
        self.assertEqual(kinds(res), ["provision_fork", "dispatch_planning"])
        self.assertEqual(engine.state_key(after), "planning.agent_running")
        self.assertEqual((after["fork"]["name"], after["fork"]["head_sha"],
                          after["fork"]["pr_number"]),
                         ("riseproject-upstreaming/proj", record["upstream"]["base_sha"], None))
        self.assertEqual(after["budget"]["attempts_used"], 1)
        self.assertEqual(after["active_task"]["dedupe_key"], "example--proj/12@g0.r0:planning")
        self.assertEqual(res.requested_effects[0]["generation"], 0)
        # Without a worker slot the request is still provisioned, and waits
        # in `planning.idle` with no task.
        res, waiting = select(record, slots=0)
        self.assertEqual((kinds(res), engine.state_key(waiting)),
                         (["begin_provisioning"], "queued.provisioning"))
        res, waiting = select(waiting, slots=0, provisioned=True)
        self.assertEqual((kinds(res), engine.state_key(waiting)),
                         (["provision_fork"], "planning.idle"))
        self.assertIsNone(waiting["active_task"])
        self.assertEqual(waiting["budget"]["attempts_used"], 0)
        self.assertEqual(res.requested_effects, [])
        res, still = select(waiting, slots=0)
        self.assertEqual((kinds(res), still), ([], waiting))
        res, after = select(waiting)
        self.assertEqual(kinds(res), ["dispatch_planning"])
        self.assertEqual(engine.state_key(after), "planning.agent_running")
        # A paused request changes nothing.
        paused = dict(record, paused=True, paused_at=NOW, paused_reason="x", paused_by="u")
        res, same = select(paused)
        self.assertEqual((kinds(res), same), ([], paused))

    def test_task_total_spent_waits_once_the_fork_is_provisioned(self):
        limit = lc.budget_limit("task_total", POLICY)
        record = contribution(phase="queued", activity="idle", fork=None)
        record = dict(record, budget=dict(record["budget"], attempts_used=limit))
        res, begun = select(record)
        self.assertEqual(kinds(res), ["begin_provisioning"])
        # Provisioning requests no task: a spent `task_total` does not stop it.
        res, waiting = select(begun, provisioned=True)
        self.assertEqual(kinds(res), ["provision_fork", "exhaust_task_total"])
        self.assertEqual(engine.state_key(waiting), "planning.waiting_human")
        self.assertEqual(waiting["fork"]["name"], "riseproject-upstreaming/proj")

    def test_the_task_follows_the_row_and_the_pending_feedback(self):
        # A refreshed plan that returns to the fork with no failing CI job and
        # no pending feedback is answered by a patch.
        base = contribution(phase="planning", activity="agent_running", plan_evidence_id="plan-1",
                            scope_paths=["a"], refresh={"command_id": "c", "reason": "r", "from_phase": "development",
                                     "head_sha": SHA_A, "pr_number": 7})
        fix = dict(base, phase="development", activity="fix_needed", refresh=None)
        res, after = select(fix)
        self.assertEqual(kinds(res), ["request_patch"])
        self.assertEqual(after["active_task"]["task"], "development_patch")
        # Pending feedback to answer: a repair, still by `request_patch`.
        feedback = dict(fix, pending_feedback_evidence_ids=["review-1"])
        res, after = select(feedback, evidence={"review-1": {"evidence_id": "review-1",
                                                             "kind": "human_relay"}})
        self.assertEqual(kinds(res), ["request_patch"])
        self.assertEqual(after["active_task"]["task"], "development_repair")
        # A failing job: `request_repair`.
        failing = dict(fix, last_ci_evidence_id="ci-9")
        res, after = select(failing, evidence={"ci-9": ci_record("ci-9", SHA_A,
                                                                 failing="build riscv64")})
        self.assertEqual(kinds(res), ["request_repair"])
        self.assertEqual(after["active_task"]["task"], "development_repair")

    def test_a_rejected_outcome_charges_failed_tasks_whatever_progress_it_reports(self):
        for name in ("rejected_validation", "worker_blocked"):
            for phase in ("development", "upstream_review"):
                with self.subTest(result=name, phase=phase):
                    extra = {"upstream_pr": copy.deepcopy(UPSTREAM_PR)} \
                        if phase == "upstream_review" else {}
                    record = requested(contribution(phase=phase, activity="fix_needed",
                                                    plan_evidence_id="plan-1", **extra),
                                       "upstream_revision" if phase == "upstream_review"
                                       else "development_patch")
                    pub = publication(record, name)
                    pub = dict(pub, proposal=dict(pub.get("proposal") or {},
                                                  progress="new_causal_evidence"),
                               task={"contribution_id": record["contribution_id"],
                                     "revision": record["revision"], "generation": 0,
                                     "dedupe_key": record["active_task"]["dedupe_key"]})
                    folded, _staged = reconcile.apply_publication(record, pub, now=NOW,
                                                                  policy=POLICY)
                    self.assertEqual(folded["budget"]["failed_tasks"],
                                     record["budget"]["failed_tasks"] + 1)

    def test_repair_charges_task_total_at_allocation_and_failed_tasks_at_its_end(self):
        record = contribution(activity="fix_needed", last_ci_evidence_id="ci-9",
                              plan_evidence_id="plan-1")
        evidence = {"ci-9": ci_record("ci-9", SHA_A, failing="build riscv64")}
        res, after = select(record, evidence=evidence)
        self.assertEqual(kinds(res), ["request_repair"])
        # The failing job is named and has no count of its own.
        self.assertEqual(after["budget"],
                         dict(record["budget"], attempts_used=1))
        details = [e for k, e in res.staged if k == "events"][0]["details"]
        self.assertEqual((details["cluster"], details["charged"]),
                         ("build riscv64", ["task_total"]))
        # The next tick holds the task: nothing is charged again.
        res, again = select(after, evidence=evidence)
        self.assertEqual((kinds(res), again["budget"]), ([], after["budget"]))
        # The rejected outcome charges `failed_tasks` only.
        rejected = dict(publication(after, "rejected_validation"),
                        task={"contribution_id": after["contribution_id"],
                              "revision": after["revision"], "generation": 0,
                              "dedupe_key": after["active_task"]["dedupe_key"]})
        folded, _staged = reconcile.apply_publication(after, rejected, now=NOW, policy=POLICY)
        self.assertEqual(folded["budget"], dict(after["budget"], failed_tasks=1))

    def test_a_review_only_repair_charges_task_total_only(self):
        record = contribution(activity="fix_needed", last_ci_evidence_id="review-1",
                              pending_feedback_evidence_ids=["review-1"])
        review = {"evidence_id": "review-1", "kind": "human_relay"}
        res, after = select(record, evidence={"review-1": review})
        self.assertEqual(kinds(res), ["request_patch"])
        self.assertEqual(after["active_task"]["task"], "development_repair")
        self.assertEqual(after["budget"], dict(record["budget"], attempts_used=1))
        [event] = [e for k, e in res.staged if k == "events"]
        self.assertEqual(event["details"]["charged"], ["task_total"])

    def test_the_first_patch_after_a_pause_is_a_patch(self):
        record = requested(contribution(plan_evidence_id="plan-1"), "development_patch")
        paused = apply_command(record, commands.parse("/upstreaming pause")).record
        resumed = apply_command(paused, commands.parse(
            f"/upstreaming resume revision={paused['revision']} reason=go")).record
        res, after = select(resumed)
        self.assertEqual(kinds(res), ["request_patch"])
        self.assertEqual(after["active_task"]["task"], "development_patch")
        self.assertEqual(after["active_task"]["reason_ids"], ["plan-1"])

    def test_feedback_ids_are_carried_exactly(self):
        record = contribution(activity="fix_needed", pending_feedback_evidence_ids=["r-1", "r-2"])
        res, after = select(record)
        self.assertEqual(after["active_task"]["feedback_evidence_ids"], ["r-1", "r-2"])
        self.assertEqual(res.requested_effects[0]["feedback_evidence_ids"], ["r-1", "r-2"])
        # Feedback recorded while the task runs is not carried.
        later = dict(after, pending_feedback_evidence_ids=["r-1", "r-2", "r-3"])
        request = tasks.request_from_active(later)
        self.assertEqual(request["feedback_evidence_ids"], ["r-1", "r-2"])
        node = task_node(request, later, allowed_paths=["a"])
        self.assertEqual((node["payload"]["feedback_evidence_ids"], node["payload"]["generation"],
                          node["payload"]["dedupe_key"]),
                         (["r-1", "r-2"], 0, after["active_task"]["dedupe_key"]))
        # A fresh graph for the same task carries the same ids.
        out, event, _decision = reconcile._terminal_task(later, later["active_task"], "cancelled",
                                                         now=T, policy=POLICY)
        self.assertEqual(out["active_task"]["feedback_evidence_ids"], ["r-1", "r-2"])
        self.assertEqual(out["pending_feedback_evidence_ids"], ["r-1", "r-2", "r-3"])
        # A pause clears the task and keeps the pending feedback.
        paused = apply_command(later, commands.parse("/upstreaming pause")).record
        self.assertIsNone(paused["active_task"])
        self.assertEqual(paused["pending_feedback_evidence_ids"], ["r-1", "r-2", "r-3"])

    def test_task_of_another_generation_is_not_dispatched(self):
        record = requested(contribution(generation=1, revision=3))
        self.assertIsNotNone(tasks.request_from_active(record))
        stale = copy.deepcopy(record)
        stale["active_task"]["generation"] = 0
        self.assertIsNone(tasks.request_from_active(stale))


class TestExhaustion(unittest.TestCase):
    """Each exhausted budget leads to the wait that names it, and the resume
    starts exactly that counter again."""

    def spent(self, record, **counts):
        budget = dict(record["budget"])
        for name, value in counts.items():
            budget[name] = value
        return dict(record, budget=budget)

    def resume(self, record):
        return apply_command(record, commands.parse(
            f"/upstreaming resume revision={record['revision']} reason=go"))

    def test_task_total_waits_for_a_human_and_resume_restarts_it(self):
        limit = lc.budget_limit("task_total", POLICY)
        for record in (contribution(phase="planning", activity="idle"),
                       contribution(phase="queued", activity="idle", fork=None),
                       contribution(activity="fix_needed")):
            with self.subTest(state=engine.state_key(record)):
                record = self.spent(record, attempts_used=limit, failed_tasks=1)
                res, waiting = select(record)
                if engine.state_key(record) == "queued.idle":
                    # Provisioning begins first, in a commit of its own.
                    self.assertEqual(kinds(res), ["begin_provisioning"])
                    res, waiting = select(waiting, provisioned=True)
                    self.assertEqual(kinds(res)[0], "provision_fork")
                self.assertEqual(res.requested_effects, [])
                self.assertEqual(kinds(res)[-1], "exhaust_task_total")
                self.assertEqual(waiting["activity"], "waiting_human")
                self.assertEqual((waiting["pending_human_action"]["kind"],
                                  waiting["pending_human_action"]["counter"]),
                                 ("task_budget_exhausted", "task_total"))
                details = [e for k, e in res.staged if k == "events"][-1]["details"]
                self.assertEqual((details["count"], details["limit"]), (limit, limit))
                out = self.resume(waiting)
                self.assertTrue(out.accepted, out.reason)
                self.assertEqual(out.event["details"]["restarted"],
                                 {"counter": "task_total", "count": limit})
                self.assertEqual(out.record["budget"],
                                 dict(waiting["budget"], attempts_used=0))

    def test_a_task_that_ended_without_a_result_waits_naming_its_counter(self):
        record = requested(contribution(revision=2))
        attempts = []
        for _ in range(lc.budget_limit("failed_tasks", POLICY)):
            new, event, decision = reconcile._terminal_task(record, record["active_task"],
                                                            "completed", now=T, policy=POLICY)
            attempts.append(event["kind"])
            record = new
        # Every failure is counted: the one that reaches the limit gets no
        # fresh task.
        limit = lc.budget_limit("failed_tasks", POLICY)
        self.assertEqual(attempts, ["allocate_task_retry"] * (limit - 1)
                         + ["exhaust_failed_tasks"])
        self.assertEqual((record["pending_human_action"]["kind"],
                          record["pending_human_action"]["counter"]), ("task_failed", "failed_tasks"))
        self.assertEqual(record["budget"]["failed_tasks"], limit)
        self.assertEqual(record["budget"]["attempts_used"], limit - 1)
        self.assertEqual(record["revision"], 2 + limit - 1)
        # A fresh graph each time: generation and revision in the task id.
        out = self.resume(record)
        self.assertTrue(out.accepted, out.reason)
        self.assertEqual(engine.state_key(out.record), "development.fix_needed")
        self.assertEqual(out.event["details"]["restarted"],
                         {"counter": "failed_tasks", "count": limit})
        self.assertEqual(out.record["budget"], dict(record["budget"], failed_tasks=0))
        # With `task_total` exhausted the wait names `task_total`.
        spent = self.spent(requested(contribution(revision=2)),
                           attempts_used=lc.budget_limit("task_total", POLICY))
        new, _event, _decision = reconcile._terminal_task(spent, spent["active_task"], "cancelled",
                                                          now=T, policy=POLICY)
        self.assertEqual(new["pending_human_action"]["counter"], "task_total")

    def test_exhausted_recovery_names_task_total_when_both_are_spent(self):
        total = lc.budget_limit("task_total", POLICY)
        recovery = lc.budget_limit("failed_tasks", POLICY)
        # `failed_tasks` is spent by the failure that reaches its limit.
        cases = (("both", total, recovery - 1, "task_total", ["task_total"]),
                 ("failed_tasks", 1, recovery - 1, "failed_tasks", ["failed_tasks"]),
                 ("task_total", total, 0, "task_total", ["task_total"]))
        for label, used, failed, counter, exhausted in cases:
            with self.subTest(spent=label):
                record = self.spent(requested(contribution(revision=2)), attempts_used=used,
                                    failed_tasks=failed)
                new, event, _decision = controller.terminal_task(
                    record, record["active_task"], "completed", now=T, policy=POLICY)
                self.assertEqual(event["kind"], "exhaust_failed_tasks")
                self.assertEqual(new["pending_human_action"]["counter"], counter)
                self.assertEqual(sorted(event["details"]["exhausted"]), sorted(exhausted))
                # The failure itself is counted.
                self.assertEqual(new["budget"]["failed_tasks"], failed + 1)
        # One resume from the wait with both spent makes a task possible
        # again: no task is requested while `task_total` is spent.
        record = self.spent(requested(contribution(revision=2)), attempts_used=total,
                            failed_tasks=0)
        waiting, _event, _decision = controller.terminal_task(
            record, record["active_task"], "completed", now=T, policy=POLICY)
        out = self.resume(waiting)
        self.assertTrue(out.accepted, out.reason)
        self.assertEqual(out.event["details"]["restarted"]["counter"], "task_total")
        self.assertEqual(out.record["budget"]["attempts_used"], 0)
        res, allocated = select(out.record)
        self.assertEqual(kinds(res), ["request_patch"])
        self.assertEqual(allocated["active_task"]["attempt"], 1)
        retried, event, _decision = controller.terminal_task(
            allocated, allocated["active_task"], "completed", now=T, policy=POLICY)
        self.assertEqual(event["kind"], "allocate_task_retry")
        self.assertEqual(sorted(event["details"]["charged"]), ["failed_tasks", "task_total"])
        self.assertEqual(retried["active_task"]["attempt"], 2)
        self.assertEqual(retried["budget"]["failed_tasks"],
                         allocated["budget"]["failed_tasks"] + 1)

    def test_terminal_work_retry_is_refused_without_the_bound_identity(self):
        # A record holding a task always has the identity bound (see
        # `controller.terminal_task`); were it unbound, the controller
        # neither allocates a fresh graph nor exhausts the recovery.
        record = requested(contribution(revision=2))
        for missing in ("repository_id", "base_ref", "base_sha"):
            with self.subTest(missing=missing):
                unbound = dict(record, upstream=dict(record["upstream"], **{missing: None}))
                out = take(
                    unbound, "allocate_task_retry", policy=POLICY, now=T.isoformat(),
                    facts={"task_terminal_without_result"},
                    values={"active_task": dict(unbound["active_task"])})
                self.assertFalse(out.accepted)
                self.assertIn("the upstream identity and base are not bound", out.reason)
                new, event, decision = controller.terminal_task(
                    unbound, unbound["active_task"], "completed", now=T, policy=POLICY)
                self.assertEqual((new, event), (None, None))
                self.assertTrue(decision.startswith("A terminal task: "), decision)

    def test_terminal_work_retry_is_a_new_task(self):
        record = requested(contribution(generation=2, revision=7))
        new, event, _decision = reconcile._terminal_task(record, record["active_task"], "cancelled",
                                                         now=T, policy=POLICY)
        self.assertEqual(new["active_task"]["dedupe_key"],
                         "example--proj/12@g2.r8:development_repair")
        self.assertEqual((new["active_task"]["attempt"], new["active_task"]["generation"]), (2, 2))
        self.assertNotEqual(new["active_task"]["dedupe_key"],
                            record["active_task"]["dedupe_key"])
        record = dict(record, active_task=dict(record["active_task"],
                                               launched_at=(T - timedelta(hours=1)).isoformat()))
        staged, _report = reconcile.task_run_recovery(
            {"c": record}, runs=[], readings={}, now=T, policy=POLICY)
        self.assertEqual([e["kind"] for k, e in staged if k == "events"], ["allocate_task_retry"])

    def test_planning_without_a_usable_plan(self):
        record = requested(contribution(phase="planning"), "planning")
        limit = lc.budget_limit("failed_tasks", POLICY)
        for decision in (None, "maybe"):
            with self.subTest(decision=decision):
                name = "planning_without_plan" if decision is None else "planning_develop"
                pub = result(record, name)
                if decision:
                    pub["plan"] = {"proposal": {"decision": decision}}
                new, staged = reconcile.apply_publication(record, pub, now=NOW, policy=POLICY,
                                                          worker_run_id="555")
                self.assertEqual([e["kind"] for k, e in staged if k == "events"], ["reject_plan"])
                self.assertEqual(engine.state_key(new), "planning.idle")
                self.assertEqual(new["budget"]["failed_tasks"], 1)
                self.assertEqual(new["revision"], record["revision"] + 1)
                # Planning runs again while the counter remains.
                res, again = select(new)
                self.assertEqual(kinds(res), ["dispatch_planning"])
                # The rejection that reaches the limit is counted like the
                # others, and the tick waits for a human from `planning.idle`.
                last = self.spent(record, failed_tasks=limit - 1)
                new, staged = reconcile.apply_publication(last, pub, now=NOW, policy=POLICY,
                                                          worker_run_id="555")
                self.assertEqual([e["kind"] for k, e in staged if k == "events"], ["reject_plan"])
                self.assertEqual((engine.state_key(new), new["budget"]["failed_tasks"]),
                                 ("planning.idle", limit))
                res, waiting = select(new)
                self.assertEqual(kinds(res), ["exhaust_failed_tasks"])
                self.assertEqual(res.requested_effects, [])
                self.assertEqual((engine.state_key(waiting),
                                  waiting["pending_human_action"]["kind"],
                                  waiting["pending_human_action"]["counter"]),
                                 ("planning.waiting_human", "planning_failed", "failed_tasks"))
                out = self.resume(waiting)
                self.assertTrue(out.accepted, out.reason)
                self.assertEqual(out.record["budget"],
                                 dict(waiting["budget"], failed_tasks=0))

    def test_spent_failed_tasks_wait_for_a_human_where_a_repair_is_due(self):
        evidence = {"ci-9": ci_record("ci-9", SHA_A, failing="build riscv64")}
        limit = lc.budget_limit("failed_tasks", POLICY)
        record = contribution(activity="fix_needed", last_ci_evidence_id="ci-9")
        record["budget"]["failed_tasks"] = limit
        res, waiting = select(record, evidence=evidence)
        self.assertEqual(kinds(res), ["exhaust_failed_tasks"])
        self.assertEqual(engine.state_key(waiting), "development.waiting_human")
        self.assertEqual((waiting["pending_human_action"]["kind"],
                          waiting["pending_human_action"]["counter"]),
                         ("repair_budget_exhausted", "failed_tasks"))
        [event] = [e for k, e in res.staged if k == "events"]
        self.assertEqual((event["details"]["counter"], event["details"]["count"],
                          event["details"]["limit"], event["details"]["cluster"]),
                         ("failed_tasks", limit, limit, "build riscv64"))
        # Nothing is planned again and no count is started again by the wait.
        self.assertIsNone(waiting["refresh"])
        self.assertIsNone(waiting["parked_reason"])
        self.assertEqual(waiting["budget"], record["budget"])
        self.assertEqual(waiting["plan_evidence_id"], record["plan_evidence_id"])
        # The resume starts the named counter again, and no other.
        out = self.resume(waiting)
        self.assertEqual(out.event["kind"], "resume_development")
        self.assertEqual(engine.state_key(out.record), "development.fix_needed")
        self.assertEqual(out.record["budget"],
                         dict(waiting["budget"], failed_tasks=0))
        # Another failing job has no count of its own: it waits too.
        other = dict(record, last_ci_evidence_id="ci-10")
        res, after = select(other, evidence={"ci-10": ci_record("ci-10", SHA_A, failing="other job")})
        self.assertEqual(kinds(res), ["exhaust_failed_tasks"])
        # Below the limit a repair is requested, whatever job fails.
        below = self.spent(other, failed_tasks=limit - 1)
        res, after = select(below, evidence={"ci-10": ci_record("ci-10", SHA_A, failing="other job")})
        self.assertEqual(kinds(res), ["request_repair"])
        self.assertEqual(after["budget"], dict(below["budget"], attempts_used=1))
        # Evidence missing from the store is an error of the contribution.
        with self.assertRaises(isolation.ProcessingError) as raised:
            select(record)
        self.assertIsInstance(raised.exception.error, controller.MissingEvidence)

    def test_upstream_revision_exhaustion_names_the_counter(self):
        record = contribution(phase="upstream_review", activity="fix_needed",
                              upstream_pr=copy.deepcopy(UPSTREAM_PR),
                              pending_feedback_evidence_ids=["review-1"])
        record["budget"]["failed_tasks"] = lc.budget_limit("failed_tasks", POLICY)
        res, waiting = select(record)
        self.assertEqual(kinds(res), ["exhaust_failed_tasks"])
        self.assertEqual((waiting["pending_human_action"]["kind"],
                          waiting["pending_human_action"]["counter"]),
                         ("repair_budget_exhausted", "failed_tasks"))
        out = self.resume(waiting)
        self.assertTrue(out.accepted, out.reason)
        self.assertEqual(out.record["budget"], dict(waiting["budget"], failed_tasks=0))
        fresh = dict(record, budget=dict(record["budget"], failed_tasks=0))
        res, after = select(fresh)
        self.assertEqual(kinds(res), ["request_review_revision"])
        self.assertEqual(after["budget"]["attempts_used"], 1)

    def test_a_published_patch_is_counted_until_tests_pass(self):
        record = requested(contribution(revision=3))
        record["budget"]["failed_tasks"] = 1
        new, _staged = reconcile.apply_publication(record, result(record, "published"), now=NOW,
                                                   policy=POLICY)
        self.assertEqual(new["budget"]["failed_tasks"], 2)

    def test_every_published_row_counts_the_task_as_a_row_effect(self):
        for source, verb in (("development.agent_running", "record_pushed_patch"),
                            ("upstream_review.agent_running", "record_pushed_revision")):
            with self.subTest(state=source, verb=verb):
                edge = lc.find_edge(source, verb)
                rec, kwargs = scenario(source, verb, edge.transition)
                rec["budget"] = dict(rec["budget"], failed_tasks=1)
                out = take(rec, verb, **kwargs)
                self.assertTrue(out.accepted, out.reason)
                self.assertEqual(out.record["budget"]["failed_tasks"], 2)
                self.assertIn("failed_tasks", out.event["details"]["charged"])

    def test_only_passing_tests_or_an_accepted_plan_or_rewrite_start_failed_tasks_again(self):
        seen = set()
        for edge in lc.table_edges():
            if lc.FAILED_TASKS not in edge.transition.effects.clears:
                continue
            seen.add(edge.verb)
            with self.subTest(state=edge.source, verb=edge.verb):
                rec, kwargs = scenario(edge.source, edge.verb, edge.transition)
                rec["budget"] = dict(rec["budget"], failed_tasks=2)
                kwargs["counts"] = {k: v for k, v in kwargs["counts"].items()
                                    if k != "failed_tasks"}
                out = take(rec, edge.verb, **kwargs)
                self.assertTrue(out.accepted, out.reason)
                self.assertEqual(out.record["budget"]["failed_tasks"], 0)
        self.assertEqual(seen, set(lc.FAILED_TASKS_RESTART_VERBS) | {"record_actionable_review"})
        # The write beside the row keeps to the admitted scope.
        with self.assertRaises(lc.TransitionError):
            engine.record_beside(contribution(), "patch_published", now=NOW,
                                 budget=dict(contribution()["budget"], failed_tasks=0))


class TestFailingJob(unittest.TestCase):
    def test_the_first_executed_blocking_job_of_the_head(self):
        passing = ci_record("ci-1", SHA_A)
        self.assertIsNone(ci_evidence.failing_job(passing, SHA_A))
        failing = ci_record("ci-1", SHA_A, failing="build riscv64")
        self.assertEqual(ci_evidence.failing_job(failing, SHA_A), "build riscv64")
        self.assertIsNone(ci_evidence.failing_job(failing, SHA_B))
        self.assertIsNone(ci_evidence.failing_job(None, SHA_A))
        self.assertIsNone(ci_evidence.failing_job({"kind": "human_relay"}, SHA_A))
        jobs = failing["ci"]["jobs"]
        two = copy.deepcopy(failing)
        two["ci"]["jobs"] = [
            dict(jobs[0], name="publish wheels", conclusion="failure"),
            dict(jobs[0], name="lint", conclusion="cancelled", executed=False),
            dict(jobs[0], name="test", conclusion="failure"),
            dict(jobs[0], name="build", conclusion="failure")]
        self.assertEqual(ci_evidence.failing_job(two, SHA_A), "test")
        label = copy.deepcopy(passing)
        label["limitations"] = [
            "job 'build riscv64' failed runner-label check 'ubuntu-24.04-riscv': labels []"]
        self.assertEqual(ci_evidence.failing_job(label, SHA_A), "build riscv64")

    def test_the_failing_job_has_no_count_of_its_own(self):
        """One counter limits the repairs, whatever job fails: the tasks
        that failed for another job count for this one too."""
        limit = lc.budget_limit("failed_tasks", POLICY)
        for job in ("build riscv64", "lint"):
            with self.subTest(job=job):
                evidence = {"ci-9": ci_record("ci-9", SHA_A, failing=job)}
                record = contribution(activity="fix_needed", last_ci_evidence_id="ci-9")
                record["budget"]["failed_tasks"] = limit - 1
                res, after = select(record, evidence=evidence)
                self.assertEqual(kinds(res), ["request_repair"])
                self.assertEqual(after["budget"], dict(record["budget"], attempts_used=1))
                record["budget"]["failed_tasks"] = limit
                res, _after = select(record, evidence=evidence)
                self.assertEqual(kinds(res), ["exhaust_failed_tasks"])

    def test_an_executed_failure_comes_before_a_runner_label_limitation(self):
        failing = ci_record("ci-1", SHA_A, failing="test")
        failing["limitations"] = [
            "job 'build riscv64' failed runner-label check 'ubuntu-24.04-riscv': labels []"]
        self.assertEqual(ci_evidence.failing_job(failing, SHA_A), "test")

    def test_a_job_named_by_a_limitation_is_an_event_detail_only(self):
        name = "build riscv64; rm -rf /"
        label = ci_record("ci-9", SHA_A)
        label["limitations"] = [
            f"job '{name}' failed runner-label check 'ubuntu-24.04-riscv': labels []"]
        record = contribution(activity="fix_needed", last_ci_evidence_id="ci-9")
        res, after = select(record, evidence={"ci-9": label})
        self.assertEqual(kinds(res), ["request_repair"])
        self.assertNotIn(name, repr(after["budget"]))
        details = [e for k, e in res.staged if k == "events"][0]["details"]
        self.assertEqual(details["cluster"], name)
        # The name is an event detail; the task request
        # carries no job to run.
        self.assertNotIn(name, repr(res.requested_effects))

    def test_the_engine_decides_it_from_the_recorded_evidence(self):
        rec = contribution(activity="fix_needed", last_ci_evidence_id="ci-1")
        self.assertEqual(engine.recorded_failing_job(rec, None), (False, None))
        self.assertEqual(engine.recorded_failing_job(rec, ci_record("ci-2", SHA_A, failing="x")),
                         (False, None))
        self.assertEqual(engine.recorded_failing_job(rec, ci_record("ci-1", SHA_A, failing="x")),
                         (True, "x"))
        self.assertEqual(engine.recorded_failing_job(dict(rec, last_ci_evidence_id=None), None),
                         (True, None))
        upstream = dict(rec, upstream_pr=dict(UPSTREAM_PR, head_sha=SHA_B))
        self.assertEqual(engine.recorded_failing_job(upstream, ci_record("ci-1", SHA_A,
                                                                         failing="x")),
                         (True, None))

    def test_failing_evidence_of_a_clean_head_is_evidence_of_its_candidate(self):
        failing = ci_record("ci-1", SHA_C, failing="build riscv64")
        same = ci_evidence.for_clean_head(failing, candidate=SHA_C, ref="riscv64",
                                          dev_ref="riscv64-dev")
        self.assertIs(same, failing)
        before = copy.deepcopy(failing)
        annotated = ci_evidence.for_clean_head(failing, candidate=SHA_A, ref="riscv64",
                                               dev_ref="riscv64-dev")
        self.assertEqual(failing, before)
        self.assertEqual((annotated["ci"]["head_sha"], annotated["ci"]["candidate_head_sha"]),
                         (SHA_C, SHA_A))
        self.assertEqual(annotated["limitations"][0],
                         f"CI ran on the clean head {SHA_C} of `riscv64`: the series of {SHA_A} "
                         "on `riscv64-dev` without its debug commits")
        schemas.validate("evidence", annotated)
        self.assertEqual(ci_evidence.failing_job(annotated, SHA_C), "build riscv64")
        self.assertEqual(ci_evidence.failing_job(annotated, SHA_A), "build riscv64")
        self.assertIsNone(ci_evidence.failing_job(annotated, SHA_B))
        self.assertIsNone(ci_evidence.failing_job(failing, SHA_A))
        rec = contribution(activity="fix_needed", last_ci_evidence_id="ci-1")
        rec["fork"]["head_sha"] = SHA_A
        self.assertEqual(engine.recorded_failing_job(rec, annotated), (True, "build riscv64"))
        rec["fork"]["head_sha"] = SHA_B
        self.assertEqual(engine.recorded_failing_job(rec, annotated), (True, None))


class TestLiveRecord(unittest.TestCase):
    def test_the_submission_gate_allocates_nothing(self):
        from tests.test_live_handoff_migration import migrated

        record = migrated()
        for at in (T, T + timedelta(days=1)):
            res, after = select(record, now=at)
            self.assertEqual((res.requested_effects, after), ([], record))


if __name__ == "__main__":
    unittest.main()
