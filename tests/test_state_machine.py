# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Graph properties of the lifecycle table and drift of the pages generated from it."""

import dataclasses
import json
import re
import unittest
from pathlib import Path
from unittest import mock

import yaml

from pipeline import lifecycle as lc
from pipeline import tick as tick_module
from scripts import generate_state_machine_doc as gen
from scripts.state_machine_decisions import (
    DECISIONS,
    FURTHER_CHANGES,
    OPEN_ITEMS,
    SETTLED_OPEN_ITEMS,
)
from tests import helpers

ROOT = Path(__file__).parents[1]
POLICY = yaml.safe_load((ROOT / "policy.yaml").read_text())


def policy_value(key: str):
    value = POLICY
    for part in key.split("."):
        value = value[part]
    return value


class TestLifecycleTable(unittest.TestCase):
    def test_consistency_check_passes(self):
        self.assertEqual(lc.check_table(POLICY), [])

    def test_states_are_phase_activity(self):
        self.assertIn(lc.INITIAL_STATE, lc.LIFECYCLE)
        for state in lc.LIFECYCLE:
            phase, activity = state.split(".")
            self.assertTrue(phase and activity, state)

    def test_every_target_exists_and_verbs_are_unique_per_state(self):
        for state in lc.LIFECYCLE:
            verbs = [e.verb for e in lc.state_edges(state)]
            self.assertEqual(len(verbs), len(set(verbs)), state)
            for e in lc.state_edges(state):
                self.assertIn(e.target, lc.LIFECYCLE, (state, e.verb))
                self.assertTrue(e.transition.guard, (state, e.verb))
                if e.transition.trigger == lc.Trigger.COMMAND:
                    self.assertTrue(e.transition.command, (state, e.verb))

    def test_every_state_is_reachable_from_the_initial_state(self):
        reached, todo = {lc.INITIAL_STATE}, [lc.INITIAL_STATE]
        while todo:
            for e in lc.state_edges(todo.pop()):
                if e.target not in reached:
                    reached.add(e.target)
                    todo.append(e.target)
        self.assertEqual(reached, set(lc.LIFECYCLE))

    def test_terminal_states_have_no_exits_and_others_do(self):
        self.assertEqual(lc.TERMINAL_STATES, {"released.idle", "closed.idle"})
        for state, spec in lc.LIFECYCLE.items():
            leaves = [e for e in lc.state_edges(state) if e.target != state]
            if state in lc.TERMINAL_STATES:
                self.assertEqual(leaves, [], state)
                self.assertEqual([e.verb for e in lc.state_edges(state)], ["record_late_effect"])
            else:
                self.assertTrue(leaves, state)
        self.assertNotIn("waiting_capacity", {s.split(".")[1] for s in lc.LIFECYCLE})

    def test_locked_upstream_pr_wait_has_exactly_four_exits(self):
        exits = {e.verb: e.target for e in lc.state_edges("handoff.waiting_upstream_pr")
                 if e.target != "handoff.waiting_upstream_pr"}
        self.assertEqual(exits, {"verify_upstream_pr": "upstream_review.waiting_ci_or_review",
                                 "retract_submission": "development.fix_needed",
                                 "refresh_planning": "queued.idle",
                                 "withdraw_deleted_issue": "closed.idle"})
        self.assertEqual(lc.find_edge("handoff.waiting_upstream_pr", "refresh_planning").transition.guard,
                         lc.find_edge("handoff.waiting_upstream_pr", "retract_submission").transition.guard)

    def test_rules_expand_into_the_table(self):
        self.assertEqual(set(lc.RULES), {"park_contribution", "abandon", "record_reminder",
                                         "record_late_effect", "record_source_unavailable",
                                         "withdraw_deleted_issue"})
        # `handoff.preparing` reads the base only before its rewrite task is
        # requested: it has a row of its own, guarded by that step.
        self.assertEqual(set(lc.rule_states("record_source_unavailable")),
                         set(lc.BASE_BRANCH_WAITS) - {lc.SUBMISSION_PREPARING})
        self.assertIn(lc.SUBMISSION_PREPARING, lc.BASE_BRANCH_WAITS)
        own = lc.find_edge(lc.SUBMISSION_PREPARING, "record_source_unavailable")
        rule = lc.RULES["record_source_unavailable"].transition
        self.assertEqual((own.target, own.transition.guard, own.transition.charges),
                         (lc.SUBMISSION_PREPARING, (lc.REWRITE_DUE, *rule.guard), rule.charges))
        self.assertEqual(set(lc.rule_states("record_late_effect")), set(lc.LIFECYCLE))
        self.assertEqual(
            set(lc.rule_states("record_reminder")),
            {k for k, s in lc.LIFECYCLE.items() if s.kind in ("gate", "human_wait", "locked")})
        for state in ("handoff.awaiting_submission", "handoff.waiting_upstream_pr",
                      "handoff.waiting_human"):
            self.assertIn(state, lc.rule_states("record_reminder"))
            self.assertTrue(lc.is_rule_row(lc.find_edge(state, "record_reminder")))
        parks = set(lc.rule_states("park_contribution"))
        self.assertIn("upstream_review.waiting_human", parks)
        self.assertIn("development.agent_running", parks)
        for state in ("parked.idle", "closed.idle", "released.idle", "handoff.waiting_upstream_pr",
                      "release_wait.idle", "release_wait.waiting_human", "upstream_review.waiting_ci_or_review",
                      "upstream_review.fix_needed", "upstream_review.agent_running"):
            self.assertNotIn(state, parks)
        for verb, rule in lc.RULES.items():
            for state in lc.rule_states(verb):
                edge = lc.find_edge(state, verb)
                self.assertIs(edge.transition, rule.transition)
                self.assertEqual(edge.target, lc.resolve_target(state, rule.target))

    def test_nothing_parks_from_upstream_review_automatically(self):
        for e in lc.table_edges():
            if lc.state_phase(e.source) == "upstream_review" and e.target == "parked.idle":
                self.assertEqual((e.source, e.verb), ("upstream_review.waiting_human", "park_contribution"))
        self.assertIn("no open upstream PR", lc.find_edge("parked.idle", "restart_generation").transition.guard)
        self.assertEqual(lc.find_edge("parked.idle", "abandon").target, "closed.idle")


    def test_a_generation_end_restarts_by_refresh_and_never_by_resume(self):
        key = ("restart_generation", "queued.idle")
        restart = lc.LIFECYCLE["parked.idle"].transitions[key]
        with mock.patch.dict(lc.LIFECYCLE["parked.idle"].transitions,
                             {key: dataclasses.replace(restart, command=lc.RESUME)}):
            problems = lc.check_table(POLICY)
        self.assertIn("parked.idle: generation_end state has no `/upstreaming refresh` exit",
                      problems)
        self.assertTrue(any(p.startswith("parked.idle: generation_end state has a "
                                         "`/upstreaming resume` row") for p in problems), problems)

    def test_failed_tasks_starts_again_only_when_tests_pass_or_a_plan_is_accepted(self):
        restarting = {(e.source, e.verb) for e in lc.table_edges()
                      if lc.FAILED_TASKS in e.transition.effects.clears}
        # A human who asks for complete planning again starts it too: the
        # refresh would otherwise wait again at once after a wait for it.
        refreshes = {(e.source, e.verb) for e in lc.table_edges()
                     if e.verb == "refresh_planning"}
        self.assertTrue(refreshes)
        self.assertLessEqual(refreshes, restarting)
        # A review recorded while CI is awaited, or one that ends the wait for
        # interrupted or missing CI, starts it again: the task that follows
        # answers a review, not a failed test.
        reviews = set(lc.FAILED_TASKS_RESTART_ROWS)
        self.assertEqual(reviews, {
            ("development.waiting_ci", "record_actionable_review"),
            ("development.waiting_human", "record_actionable_review"),
            ("upstream_review.waiting_ci_or_review", "record_actionable_review")})
        self.assertLessEqual(reviews, restarting)
        self.assertNotIn(lc.FAILED_TASKS, lc.find_edge(
            "development.fix_needed", "record_actionable_review").transition.effects.clears)
        restarting -= reviews
        self.assertEqual(restarting - refreshes, {
            ("planning.agent_running", "admit_development"),
            ("handoff.preparing", "accept_submission_rewrite"),
            ("development.waiting_ci", "nominate_for_handoff"),
            ("development.waiting_ci", "return_for_feedback"),
            ("upstream_review.waiting_ci_or_review", "record_upstream_ci_pass")})
        self.assertEqual({verb for _state, verb in restarting},
                         set(lc.FAILED_TASKS_RESTART_VERBS))
        # The check reports a restarting row that no longer starts it again.
        for state, verb in sorted(restarting):
            clears = lc.find_edge(state, verb).transition.effects.clears
            with self.subTest(state=state, verb=verb):
                problems = self.mutated(state, verb,
                                        clears=self.without(clears, lc.FAILED_TASKS))
                self.assertTrue(any(p.startswith(f"{state} --{verb}-->")
                                    and lc.FAILED_TASKS in p for p in problems), problems)
        # A pushed head does not start it again: the row counts the task,
        # and so does every other row that folds the Result of a task that
        # did not end in a head whose tests pass.
        for state, verb in (("development.agent_running", "record_pushed_patch"),
                            ("upstream_review.agent_running", "record_pushed_revision"),
                            ("development.agent_running", "reject_pushed_patch"),
                            ("upstream_review.agent_running", "reject_pushed_revision")):
            row = lc.find_edge(state, verb).transition
            with self.subTest(state=state, verb=verb):
                self.assertIn("failed_tasks", row.charges)
                self.assertNotIn(lc.FAILED_TASKS, row.effects.clears)
                problems = self.mutated(state, verb,
                                        clears=(*row.effects.clears, lc.FAILED_TASKS))
                self.assertTrue(any(p.startswith(f"{state} --{verb}-->")
                                    and f"clear {lc.FAILED_TASKS}" in p for p in problems),
                                problems)
                problems = self.mutated(state, verb,
                                        charges=self.without(row.charges, "failed_tasks"))
                self.assertTrue(any(p.startswith(f"{state} --{verb}-->")
                                    and "counts in failed_tasks" in p for p in problems),
                                problems)
        for state, verb in (("planning.agent_running", "reject_plan"),
                            ("development.agent_running", "reject_patch_proposal"),
                            ("upstream_review.agent_running", "reject_patch_proposal"),
                            ("development.agent_running", "request_ci_rerun"),
                            ("handoff.preparing", "reject_submission_rewrite"),
                            ("development.agent_running", "allocate_task_retry")):
            with self.subTest(state=state, verb=verb):
                self.assertIn("failed_tasks", lc.find_edge(state, verb).transition.charges)
        # A task that asked a human, a stale patch and a failure of the
        # pipeline before the agent are not counted.
        for state, verb in (("development.agent_running", "require_clarification"),
                            ("development.agent_running", "discard_stale_patch"),
                            ("upstream_review.agent_running", "replan_revision"),
                            ("upstream_review.agent_running", "require_reviewer_answer"),
                            ("development.agent_running", "reallocate_after_pipeline_failure")):
            with self.subTest(state=state, verb=verb):
                self.assertNotIn("failed_tasks", lc.find_edge(state, verb).transition.charges)

    def mutated(self, state, verb, **changes):
        """The problems the check reports when one row is changed."""
        edge = lc.find_edge(state, verb)
        key = next(k for k in lc.LIFECYCLE[state].transitions if k[0] == verb)
        t = edge.transition
        effects = dataclasses.replace(t.effects, **{k: v for k, v in changes.items()
                                                    if k in ("sets", "clears")})
        row = dataclasses.replace(t, effects=effects, **{k: v for k, v in changes.items()
                                                         if k in ("guard", "charges")})
        with mock.patch.dict(lc.LIFECYCLE[state].transitions, {key: row}):
            return lc.check_table(POLICY)

    def without(self, entries, *names):
        return tuple(e for e in entries if e not in names)

    def test_every_task_allocation_requires_the_bound_upstream_identity(self):
        allocating = [e for e in lc.table_edges()
                      if e.transition.effects.task in ("allocate", "reallocate")]
        self.assertEqual({e.verb for e in allocating},
                         {"dispatch_planning", "request_patch", "request_repair",
                          "request_submission_rewrite",
                          "request_upstream_revision", "request_review_revision",
                          "allocate_task_retry", "reallocate_after_pipeline_failure"})
        for e in allocating:
            self.assertIn(lc.UPSTREAM_BOUND, e.transition.guard, f"{e.source} --{e.verb}-->")
        for state, verb in (("planning.idle", "dispatch_planning"),
                            ("upstream_review.fix_needed", "request_review_revision"),
                            ("development.agent_running", "allocate_task_retry")):
            with self.subTest(verb=verb):
                guard = lc.find_edge(state, verb).transition.guard
                problems = self.mutated(state, verb, guard=self.without(guard, lc.UPSTREAM_BOUND))
                self.assertTrue(any(p.startswith(f"{state} --{verb}-->") and lc.UPSTREAM_BOUND in p
                                    for p in problems), problems)

    def test_the_check_holds_the_feedback_rules(self):
        patch = lc.find_edge("development.fix_needed", "request_patch").transition
        published = lc.find_edge("development.agent_running", "record_pushed_patch").transition
        rerun = lc.find_edge("development.agent_running", "request_ci_rerun").transition
        resume = lc.find_edge("development.waiting_human", "resume_development").transition
        cases = (
            ("development.fix_needed", "request_patch",
             {"sets": self.without(patch.effects.sets, lc.TASK_FEEDBACK)}, lc.TASK_FEEDBACK),
            ("development.agent_running", "record_pushed_patch",
             {"clears": self.without(published.effects.clears, lc.CARRIED_FEEDBACK)},
             "rows that accept a pushed Result"),
            ("development.agent_running", "request_ci_rerun",
             {"guard": self.without(rerun.guard, lc.TASK_WITHOUT_FEEDBACK)},
             "a CI rerun without the guard"),
            ("development.waiting_human", "resume_development",
             {"clears": (*resume.effects.clears, "pending_feedback_evidence_ids")},
             "clears pending_feedback_evidence_ids"),
        )
        for state, verb, change, expected in cases:
            with self.subTest(verb=verb):
                problems = self.mutated(state, verb, **change)
                self.assertTrue(any(p.startswith(f"{state} --{verb}-->") and expected in p
                                    for p in problems), problems)
        for verb in ("reject_patch_proposal", "discard_stale_patch"):
            clears = lc.find_edge("development.agent_running", verb).transition.effects.clears
            self.assertFalse({"pending_feedback_evidence_ids", lc.CARRIED_FEEDBACK} & set(clears))
        self.assertEqual(lc.FEEDBACK_ANSWERED_BY, ("resume_upstream_review",))

    def test_passing_ci_with_pending_feedback_or_unmet_requirements_makes_task_due(self):
        # One row returns passing CI to development for pending feedback and
        # for unmet series requirements (`return_for_series_requirements`
        # was merged into it).
        edge = lc.find_edge("development.waiting_ci", "return_for_feedback")
        t = edge.transition
        self.assertEqual((edge.target, t.trigger, t.command, t.charges),
                         ("development.fix_needed", lc.Trigger.OBSERVATION, None, ()))
        self.assertEqual(t.guard, ("every required CI job executed and passed on the exact head",
                                   lc.FEEDBACK_OR_UNMET, "no requested task"))
        # Tests passed on the head, so `failed_tasks` starts again.
        self.assertEqual((t.effects.sets, t.effects.clears, t.effects.revision, t.effects.task),
                         (("last_ci_evidence_id", "pending_feedback_evidence_ids"),
                          (lc.FAILED_TASKS,), "bump", "keep"))
        self.assertTrue(lc.must_bump(edge))
        self.assertEqual(lc.current_name("return_for_series_requirements"), "return_for_feedback")
        nominate = lc.find_edge("development.waiting_ci", "nominate_for_handoff").transition
        self.assertIn(lc.NO_PENDING_FEEDBACK, nominate.guard)
        self.assertIn(lc.SERIES_REQUIREMENTS_MET, nominate.guard)
        self.assertEqual(lc.EXCLUSIVE_OBSERVATIONS["development.waiting_ci"],
                         ("nominate_for_handoff", "return_for_feedback"))
        self.assertIn(((lc.NO_PENDING_FEEDBACK, lc.SERIES_REQUIREMENTS_MET),
                       (lc.FEEDBACK_OR_UNMET,)), lc.EXCLUSIVE_GUARDS)
        key = next(k for k in lc.LIFECYCLE["development.waiting_ci"].transitions
                   if k[0] == "return_for_feedback")
        with mock.patch.dict(lc.LIFECYCLE["development.waiting_ci"].transitions):
            del lc.LIFECYCLE["development.waiting_ci"].transitions[key]
            problems = lc.check_table(POLICY)
        self.assertTrue(any(p.startswith("development.waiting_ci: blocks a nomination on")
                            for p in problems), problems)
        problems = self.mutated("development.waiting_ci", "return_for_feedback",
                                guard=self.without(t.guard, lc.FEEDBACK_OR_UNMET))
        self.assertTrue(any("nominate_for_handoff and return_for_feedback can apply together" in p
                            for p in problems), problems)

    def test_a_ci_failure_observed_with_a_review_applies_first_while_ci_is_awaited(self):
        state = "development.waiting_ci"
        failure = lc.find_edge(state, "record_ci_failure").transition
        review = lc.find_edge(state, "record_actionable_review").transition
        self.assertEqual(failure.guard, (lc.HEAD_FAILED,))
        self.assertEqual(review.guard, ("authorized actionable review feedback",
                                        lc.HEAD_NOT_FAILED))
        self.assertIn(((lc.HEAD_FAILED,), (lc.HEAD_NOT_FAILED,)), lc.EXCLUSIVE_GUARDS)
        self.assertEqual(lc.EXCLUSIVE_OBSERVATION_PAIRS[state],
                         (("record_ci_failure", "record_actionable_review"),
                          ("record_ci_failure", "record_ci_cancelled"),
                          ("record_ci_cancelled", "rerun_interrupted_ci"),
                          ("record_ci_cancelled", "exhaust_test_reruns")))
        # A cancel is no failure, and only a job that lost its runner is
        # rerun in development: the cancel takes `record_ci_cancelled`.
        cancelled = lc.find_edge(state, "record_ci_cancelled").transition
        self.assertEqual(cancelled.guard, (lc.HEAD_CANCELLED, lc.HEAD_NOT_FAILED))
        self.assertIn(((lc.HEAD_CANCELLED,), (lc.HEAD_NOT_CANCELLED,)), lc.EXCLUSIVE_GUARDS)
        for verb in ("rerun_interrupted_ci", "exhaust_test_reruns"):
            self.assertIn(lc.HEAD_NOT_CANCELLED, lc.find_edge(state, verb).transition.guard)
            self.assertNotIn(lc.HEAD_NOT_CANCELLED,
                             lc.find_edge("handoff.preparing", verb).transition.guard)
        # The review observed with the failure is recorded in fix_needed.
        self.assertEqual(lc.find_edge("development.fix_needed", "record_actionable_review")
                         .transition.guard, ("authorized actionable review feedback",))
        problems = self.mutated(state, "record_actionable_review",
                                guard=self.without(review.guard, lc.HEAD_NOT_FAILED))
        self.assertTrue(any("record_ci_failure and record_actionable_review can apply together"
                            in p for p in problems), problems)


    def test_no_row_launches_or_recovers_a_dispatch(self):
        verbs = {e.verb for e in lc.table_edges()}
        self.assertFalse(verbs & {"retry_dispatch", "rearm_dispatch"})
        self.assertNotIn("dispatch_recovery", lc.BUDGETS)

    def test_the_admission_sets_the_scope_coverage(self):
        for verb in ("admit_development",):
            with self.subTest(verb=verb):
                sets = lc.find_edge("planning.agent_running", verb).transition.effects.sets
                self.assertIn("scope_coverage_complete", sets)
                problems = self.mutated("planning.agent_running", verb, sets=tuple(
                    f for f in sets if f != "scope_coverage_complete"))
                self.assertTrue(any(p.startswith(f"planning.agent_running --{verb}-->")
                                    and "scope_coverage_complete" in p for p in problems),
                                problems)

    def test_the_check_holds_the_settled_rows(self):
        gate = "handoff.awaiting_submission"
        review = lc.find_edge(gate, "record_actionable_review").transition
        dev_review = lc.find_edge("development.waiting_ci", "record_actionable_review").transition
        due_review = lc.find_edge("development.fix_needed", "record_actionable_review")
        self.assertEqual((due_review.target, due_review.transition.trigger,
                          due_review.transition.effects.revision, due_review.transition.charges),
                         ("development.fix_needed", lc.Trigger.OBSERVATION, "bump", ()))
        due_review = due_review.transition
        repair = lc.find_edge(gate, "return_for_repair").transition
        clean = lc.SUBMISSION_PREPARING
        clean_repair = lc.find_edge(clean, "return_for_repair").transition
        answer = lc.find_edge("development.agent_running", "answer_feedback").transition
        revision = lc.find_edge("upstream_review.fix_needed", "request_review_revision").transition
        patch = lc.find_edge("development.fix_needed", "request_patch").transition
        cases = (
            (gate, "record_actionable_review",
             {"sets": self.without(review.effects.sets, "pending_feedback_evidence_ids")},
             "recorded as pending_feedback_evidence_ids"),
            (gate, "record_actionable_review",
             {"clears": self.without(review.effects.clears, "handoff_request")},
             "leaving the gate clears"),
            (gate, "record_actionable_review",
             {"sets": (*review.effects.sets, "last_ci_evidence_id")}, "never CI evidence"),
            ("development.waiting_ci", "record_actionable_review",
             {"clears": (*dev_review.effects.clears, "last_ci_evidence_id")}, "never CI evidence"),
            ("development.fix_needed", "record_actionable_review",
             {"sets": self.without(due_review.effects.sets, "pending_feedback_evidence_ids")},
             "recorded as pending_feedback_evidence_ids"),
            ("development.fix_needed", "record_actionable_review",
             {"sets": (*due_review.effects.sets, "last_ci_evidence_id")}, "never CI evidence"),
            (gate, "return_for_repair",
             {"sets": self.without(repair.effects.sets, "last_ci_evidence_id")},
             "records its evidence"),
            (gate, "return_for_repair",
             {"sets": (*repair.effects.sets, "pending_feedback_evidence_ids")},
             "records no pending feedback"),
            (clean, "return_for_repair",
             {"sets": self.without(clean_repair.effects.sets, "last_ci_evidence_id")},
             "records its evidence"),
            (clean, "return_for_repair",
             {"sets": (*clean_repair.effects.sets, "pending_feedback_evidence_ids")},
             "records no pending feedback"),
            (clean, "return_for_repair",
             {"clears": self.without(clean_repair.effects.clears, "handoff_request")},
             "leaving the handoff clears"),
            ("development.agent_running", "answer_feedback",
             {"clears": (*answer.effects.clears, "last_ci_evidence_id")},
             "keeps the head, the revision and the CI evidence"),
            ("development.agent_running", "answer_feedback",
             {"charges": ("failed_tasks",)}, "an answer charges nothing"),
            ("upstream_review.fix_needed", "request_review_revision",
             {"charges": (*revision.charges, "failed_tasks")}, "a request charges no failed_tasks"),
            ("upstream_review.fix_needed", "request_review_revision",
             {"guard": self.without(revision.guard, lc.CONTROLLED_REF)}, "controlled fork ref"),
            ("development.fix_needed", "request_patch",
             {"guard": (*patch.guard, "a proposal is admitted")}, "write admission only"),
        )
        for state, verb, change, expected in cases:
            with self.subTest(verb=verb, expected=expected):
                problems = self.mutated(state, verb, **change)
                self.assertTrue(any(p.startswith(f"{state} --{verb}-->") and expected in p
                                    for p in problems), problems)
        # A recorded review or explanation fences its comments: every review
        # and explanation row sets the processed ids, and the check reports
        # one that drops any of them.
        fenced = [(state, verb) for state in (gate, "development.waiting_ci",
                                              "development.fix_needed",
                                              "upstream_review.waiting_ci_or_review")
                  for verb in ("record_actionable_review", "record_explanation")
                  if verb == "record_actionable_review"
                  or state == "upstream_review.waiting_ci_or_review"]
        for state, verb in fenced:
            t = lc.find_edge(state, verb).transition
            self.assertLessEqual(set(lc._PROCESSED_IDS),
                                 {lc._field_name(x) for x in t.effects.sets}, (state, verb))
            for fence in lc._PROCESSED_IDS:
                with self.subTest(state=state, verb=verb, fence=fence):
                    problems = self.mutated(state, verb,
                                            sets=self.without(t.effects.sets, fence))
                    self.assertTrue(any(p.startswith(f"{state} --{verb}-->")
                                        and "fences its comments" in p for p in problems),
                                    problems)

    def test_the_check_holds_the_rerun_count_and_the_request_guards(self):
        head = lc.find_edge("development.waiting_ci", "record_head_change").transition
        review = lc.find_edge("upstream_review.fix_needed", "request_review_revision").transition
        patch = lc.find_edge("development.fix_needed", "request_patch").transition
        admit = lc.find_edge("planning.agent_running", "admit_development").transition
        gate = lc.find_edge("handoff.awaiting_submission", "record_actionable_review").transition
        cases = (
            ("development.waiting_ci", "record_head_change",
             {"sets": self.without(head.effects.sets, lc.RERUNS)}, lc.RERUNS),
            ("upstream_review.fix_needed", "request_review_revision",
             {"guard": (*review.guard, lc.FAILING_JOB)}, "a request states exactly one of"),
            ("development.fix_needed", "request_patch",
             {"guard": tuple("proposal or write admission" if g == "write admission" else g
                             for g in patch.guard)}, "proposal admission guard"),
            ("development.fix_needed", "request_patch",
             {"guard": self.without(patch.guard, lc.FAILED_TASKS_REMAINS)},
             f"requests a task without the guard {lc.FAILED_TASKS_REMAINS!r}"),
            ("planning.agent_running", "admit_development",
             {"guard": self.without(admit.guard, lc.PATCH_SCOPE_COMPLETE)},
             lc.PATCH_SCOPE_COMPLETE),
        )
        for state, verb, change, expected in cases:
            with self.subTest(verb=verb, expected=expected):
                problems = self.mutated(state, verb, **change)
                self.assertTrue(any(expected in p for p in problems), problems)
        problems = self.mutated("handoff.awaiting_submission", "record_actionable_review",
                                guard=self.without(gate.guard, lc.CANDIDATE_NOT_FAILED))
        self.assertIn("handoff.awaiting_submission: return_for_repair and "
                      "record_actionable_review can apply together; their guards are not "
                      "exclusive", problems)
        # Every row that requests a task charges `task_total` alone, and
        # needs that `failed_tasks` remains. The rewrite task is the
        # exception: a submission starts after tests passed, which starts
        # `failed_tasks` again.
        requests = [e for e in lc.table_edges() if e.transition.effects.task == "allocate"]
        self.assertEqual({e.verb for e in requests},
                         {"dispatch_planning", "request_patch", "request_repair",
                          "request_submission_rewrite", "request_upstream_revision",
                          "request_review_revision"})
        for e in requests:
            self.assertEqual(e.transition.charges, ("task_total",), e.verb)
            self.assertEqual(lc.FAILED_TASKS_REMAINS in e.transition.guard,
                             e.verb != "request_submission_rewrite", e.verb)
        # One count of reruns for the head, charged by both kinds of rerun.
        self.assertEqual(lc.BUDGETS["test_reruns"].counter.split(",")[0],
                         "`budget.reruns.count`")
        self.assertEqual(
            {e.verb for e in lc.table_edges() if "test_reruns" in e.transition.charges},
            {"request_ci_rerun", "rerun_interrupted_ci"})

    def test_every_work_allocation_charges_task_total(self):
        allocating = [e for e in lc.table_edges() if e.transition.effects.task in ("allocate", "reallocate")]
        self.assertEqual({e.verb for e in allocating},
                         {"dispatch_planning", "request_patch", "request_repair",
                          "request_upstream_revision", "request_review_revision",
                          "request_submission_rewrite",
                          "allocate_task_retry", "reallocate_after_pipeline_failure"})
        for e in allocating:
            if e.verb == "reallocate_after_pipeline_failure":
                # The failure of the pipeline is not the task's: nothing is charged.
                self.assertEqual(e.transition.charges, (), (e.source, e.verb))
                self.assertIn(lc.PIPELINE_FAILURE, e.transition.guard)
                continue
            self.assertIn("task_total", e.transition.charges, (e.source, e.verb))

    def test_revision_bumps_follow_the_rule(self):
        for e in lc.table_edges():
            self.assertEqual(e.transition.effects.revision == "bump", lc.must_bump(e), (e.source, e.verb))
            if e.transition.command == lc.RESUME:
                self.assertEqual(e.transition.effects.revision, "bump", (e.source, e.verb))
        self.assertEqual(lc.find_edge("queued.provisioning", "provision_fork").transition.effects.revision,
                         "keep")
        for state, verb in (("handoff.waiting_human", "resume_handoff"),
                            ("release_wait.waiting_human", "resume_release_observation")):
            self.assertEqual(lc.find_edge(state, verb).transition.effects.revision, "bump")

    def test_planning_runs_again_only_by_the_refresh_command(self):
        for e in lc.table_edges():
            replans = "refresh" in e.transition.effects.sets \
                or (e.target == lc.INITIAL_STATE and lc.state_phase(e.source) != "queued")
            if replans:
                self.assertEqual(e.transition.command, lc.REFRESH, (e.source, e.verb))
        verbs = {e.verb for e in lc.table_edges()}
        self.assertFalse(verbs & {"resume_stale", "refresh_on_exhaustion"})
        self.assertNotIn("refresh", POLICY)
        for name in ("STALE", "NOT_STALE", "FLAG_NOT_STALE", "STALE_KEY", "REFRESH_USED"):
            self.assertFalse(hasattr(lc, name), name)

    def test_exhausted_failed_tasks_in_development_wait_for_a_human(self):
        edge = lc.find_edge("development.fix_needed", "exhaust_failed_tasks")
        self.assertEqual(edge.target, "development.waiting_human")
        self.assertEqual(edge.transition.trigger, lc.Trigger.TICK)
        self.assertIn("pending_human_action=repair_budget_exhausted", edge.transition.effects.sets)
        self.assertIn(f"{lc.PENDING_COUNTER}=failed_tasks", edge.transition.effects.sets)
        self.assertEqual(lc.counters_named(edge), {"failed_tasks"})
        resume = lc.find_edge("development.waiting_human", "resume_development").transition
        self.assertIn("failed_tasks", resume.effects.restarts)
        self.assertFalse([e for e in lc.exhaustion_edges("failed_tasks")
                          if lc.LIFECYCLE[e.target].kind != "human_wait"])
        # Where a task is due, the exhaustion waits in the phase.
        self.assertEqual(
            {e.source: e.target for e in lc.table_edges() if e.verb == "exhaust_failed_tasks"
             and e.transition.trigger is lc.Trigger.TICK
             and lc.LIFECYCLE[e.source].kind != "running"},
            {"planning.idle": "planning.waiting_human",
             "development.fix_needed": "development.waiting_human",
             "handoff.preparing": "handoff.waiting_human",
             "upstream_review.fix_needed": "upstream_review.waiting_human"})

    def test_resume_targets_in_upstream_review(self):
        self.assertEqual(lc.find_edge("upstream_review.waiting_human", "resume_upstream_review").target,
                         "upstream_review.waiting_ci_or_review")
        self.assertEqual(lc.find_edge("upstream_review.waiting_human", "resume_upstream_revision").target,
                         "upstream_review.fix_needed")
        self.assertEqual(lc.find_edge("upstream_review.waiting_ci_or_review", "record_head_change").target,
                         "upstream_review.waiting_human")
        review = lc.find_edge("upstream_review.waiting_human", "resume_upstream_review").transition
        revision = lc.find_edge("upstream_review.waiting_human", "resume_upstream_revision").transition
        for kind in ("pr_closed_unmerged", "answer_reviewer", "upstream_head_changed"):
            self.assertTrue(lc._admits(review, kind) and not lc._admits(revision, kind), kind)
        for kind in ("task_failed", "repair_budget_exhausted"):
            self.assertTrue(lc._admits(revision, kind) and not lc._admits(review, kind), kind)
        self.assertIn("pending_feedback_evidence_ids", review.effects.clears)
        self.assertNotIn("pending_feedback_evidence_ids", revision.effects.clears)
        self.assertIn("not yet recorded for this head and CI run",
                      lc.find_edge("upstream_review.waiting_ci_or_review", "record_upstream_ci_failure").transition.guard)

    def test_one_state_in_which_development_task_is_due(self):
        self.assertNotIn("development.idle", lc.LIFECYCLE)
        # The fork exists before planning: the admitted plan is the one row
        # that enters the state, with no provisioning between them.
        self.assertEqual(lc.find_edge("queued.provisioning", "provision_fork").target,
                         "planning.idle")
        self.assertEqual(lc.find_edge("planning.agent_running", "admit_development").target,
                         "development.fix_needed")
        self.assertNotIn("provisioning", lc.PHASES)
        patch = lc.find_edge("development.fix_needed", "request_patch")
        repair = lc.find_edge("development.fix_needed", "request_repair")
        self.assertEqual(patch.target, repair.target)
        self.assertIn("no failing CI job is recorded for the head", patch.transition.guard)
        self.assertIn("a failing CI job is recorded for the head", repair.transition.guard)
        # A patch task needs the fork: write admission only, and no proposal before it.
        self.assertIn("write admission", patch.transition.guard)
        self.assertFalse(any("proposal" in g for g in patch.transition.guard))
        self.assertEqual([e.source for e in lc.table_edges() if e.verb == "exhaust_failed_tasks"
                          and e.source.endswith(".fix_needed")],
                         ["development.fix_needed", "upstream_review.fix_needed"])
        self.assertEqual([e.source for e in lc.table_edges() if e.verb == "refresh_planning"],
                         ["development.waiting_ci", "development.fix_needed",
                          "development.waiting_human", "handoff.awaiting_submission",
                          "handoff.waiting_human", "handoff.waiting_upstream_pr"])

    def test_resumes_of_a_human_wait_are_mutually_exclusive(self):
        waits = {k for k, s in lc.LIFECYCLE.items() if s.kind == "human_wait"}
        self.assertEqual({k for k in waits if lc.state_phase(k) == "handoff"},
                         {"handoff.waiting_human"})
        self.assertEqual(
            {e.verb: e.target for e in lc.state_edges("handoff.waiting_human")
             if e.transition.command == lc.RESUME},
            {"resume_handoff": lc.SUBMISSION_PREPARING})
        # One resume, whatever the pending action: the step that is due
        # follows from what the record holds.
        resume = lc.find_edge("handoff.waiting_human", "resume_handoff").transition
        self.assertFalse(set(resume.guard) & set(lc.PENDING_GUARDS))
        self.assertTrue(all(lc._admits(resume, kind)
                            for kind in lc.pending_kinds("handoff.waiting_human")))
        self.assertEqual(lc.pending_kinds("handoff.waiting_human"),
                         {"task_budget_exhausted", "task_failed",
                          "upstream_branch_failed", "upstream_branch_blocked", "ci_interrupted",
                          "submission_comment_failed", "clean_head_ci_missing",
                          "base_branch_unavailable", "upstream_unavailable"})
        for key in ("handoff.waiting_human", "development.waiting_human",
                    "upstream_review.waiting_human"):
            resumes = [e for e in lc.state_edges(key)
                       if e.transition.command == lc.RESUME and not lc.is_rule_row(e)]
            self.assertEqual(len(resumes) > 1, key != "handoff.waiting_human", key)
            for kind in lc.pending_kinds(key):
                applies = [e.verb for e in resumes if lc._admits(e.transition, kind)]
                self.assertEqual(len(applies), 1, (key, kind, applies))

    def test_starting_clean_head_ci_again_restarts_its_bounded_wait(self):
        for state, verb in ((lc.SUBMISSION_PREPARING, "rerun_interrupted_ci"),
                            ("handoff.waiting_human", "resume_handoff")):
            with self.subTest(verb=verb):
                self.assertIn("clean_head_ci_since",
                              lc.find_edge(state, verb).transition.effects.sets)
        # In development there is no bounded wait to restart.
        for state, verb in (("development.waiting_ci", "rerun_interrupted_ci"),
                            ("development.waiting_human", "resume_ci")):
            self.assertNotIn("clean_head_ci_since",
                             lc.find_edge(state, verb).transition.effects.sets)
        rerun = lc.find_edge(lc.SUBMISSION_PREPARING, "rerun_interrupted_ci").transition
        self.assertEqual((rerun.charges, lc.step_guard(rerun)),
                         (("test_reruns",), lc.CLEAN_HEAD_TESTS_DUE))

    def test_resume_after_exhaustion_restarts_the_named_counter(self):
        cases = (("planning.idle", "exhaust_task_total", "resume_planning", {"task_total"}),
                 ("development.fix_needed", "exhaust_task_total", "resume_development",
                  {"task_total"}),
                 ("planning.idle", "exhaust_failed_tasks", "resume_planning",
                  {"failed_tasks"}),
                 ("planning.agent_running", "exhaust_failed_tasks",
                  "resume_planning", {"failed_tasks", "task_total"}),
                 ("queued.provisioning", "exhaust_github_failures",
                  "resume_provisioning", {"github_failures"}),
                 ("development.agent_running", "exhaust_failed_tasks",
                  "resume_development", {"failed_tasks", "task_total"}),
                 ("development.fix_needed", "exhaust_failed_tasks", "resume_development",
                  {"failed_tasks"}),
                 ("development.waiting_ci", "exhaust_test_reruns", "resume_ci",
                  {"test_reruns"}),
                 (lc.SUBMISSION_PREPARING, "exhaust_test_reruns", "resume_handoff",
                  {"test_reruns"}),
                 (lc.SUBMISSION_PREPARING, "exhaust_github_failures", "resume_handoff",
                  {"github_failures"}),
                 (lc.SUBMISSION_PREPARING, "exhaust_task_total", "resume_handoff",
                  {"task_total"}),
                 (lc.SUBMISSION_PREPARING, "exhaust_failed_tasks", "resume_handoff",
                  {"failed_tasks", "task_total"}),
                 ("development.fix_needed", "exhaust_github_failures",
                  "resume_development", {"github_failures"}),
                 ("upstream_review.fix_needed", "exhaust_task_total",
                  "resume_upstream_revision", {"task_total"}),
                 ("upstream_review.fix_needed", "exhaust_failed_tasks",
                  "resume_upstream_revision", {"failed_tasks"}))
        for state, verb, resume, counters in cases:
            edge = lc.find_edge(state, verb)
            self.assertEqual(lc.counters_named(edge), counters, (state, verb))
            if len(counters) == 1:
                self.assertIn(f"{lc.PENDING_COUNTER}={next(iter(counters))}",
                              edge.transition.effects.sets)
            else:
                # The exhaustion of a task whose run ended without a usable
                # Result: the engine names the counter the failure spent.
                self.assertIn(lc.PENDING_COUNTER, edge.transition.effects.sets)
            self.assertLessEqual(counters, set(lc.find_edge(edge.target, resume).transition.effects.restarts))
        # One exhaustion verb for each counter, and no other.
        self.assertEqual(
            {e.verb for e in lc.table_edges() if lc.exhausted_budgets(e)
             and e.target != e.source and lc.LIFECYCLE[e.target].kind == "human_wait"},
            {f"exhaust_{name}" for name in lc.BUDGETS})
        self.assertEqual(set(lc.BUDGETS),
                         {"task_total", "failed_tasks", "test_reruns", "github_failures"})
        self.assertIn("The authoritative lifecycle definition is `pipeline/lifecycle.py`.",
                      gen.render_table(POLICY))

    def test_every_exhaustion_into_a_human_wait_names_its_counter(self):
        exhaustions = [e for e in lc.table_edges() if lc.exhausted_budgets(e)
                       and e.target != e.source and lc.LIFECYCLE[e.target].kind == "human_wait"]
        self.assertEqual({b for e in exhaustions for b in lc.exhausted_budgets(e)},
                         set(lc.BUDGETS))
        for e in exhaustions:
            named = lc.counters_named(e)
            self.assertTrue(named, (e.source, e.verb))
            kinds = [k for s in e.transition.effects.sets
                     if s.startswith("pending_human_action=")
                     for k in s.partition("=")[2].split("|")]
            resumes = [x for x in lc.state_edges(e.target) if x.transition.command == lc.RESUME
                       and all(lc._admits(x.transition, k) for k in kinds)]
            self.assertTrue(resumes, e.target)
            for x in resumes:
                self.assertLessEqual(named, set(x.transition.effects.restarts),
                                     (e.source, e.verb, x.verb))
        restarting = {(e.source, e.verb) for e in lc.table_edges()
                      if e.transition.effects.restarts and not lc.is_rule_row(e)}
        self.assertEqual(restarting, {
            ("planning.waiting_human", "resume_planning"),
            ("queued.waiting_human", "resume_provisioning"),
            ("development.waiting_human", "resume_ci"),
            ("development.waiting_human", "resume_development"),
            ("development.waiting_human", "record_actionable_review"),
            ("handoff.waiting_human", "resume_handoff"),
            ("upstream_review.waiting_human", "resume_upstream_revision"),
        ("upstream_review.waiting_human", "resume_renamed_base"),
        *((wait, "resume_upstream_read") for wait in lc.UPSTREAM_READ_RESUMES)})
        self.assertEqual({v for v, r in lc.RULES.items() if r.transition.effects.restarts},
                         set())

    def test_task_total_found_while_work_runs_takes_one_resume(self):
        resumes = {"planning": "resume_planning", "development": "resume_development",
                   "upstream_review": "resume_upstream_revision"}
        for phase, resume in resumes.items():
            edge = lc.find_edge(f"{phase}.agent_running", "exhaust_failed_tasks")
            self.assertEqual(edge.target, f"{phase}.waiting_human")
            self.assertEqual({"task_total", "failed_tasks"}, lc.counters_named(edge))
            self.assertIn("with `task_total` when that budget is exhausted (also when "
                          "`failed_tasks` is spent too) and `failed_tasks` otherwise",
                          edge.transition.description)
            # The failure that reaches the limit is counted by the row.
            self.assertIn("failed_tasks", edge.transition.charges)
            restarts = lc.find_edge(edge.target, resume).transition.effects.restarts
            self.assertIn("task_total", restarts)
            self.assertIn("failed_tasks", restarts)

    def test_task_total_found_when_development_work_is_due_waits_for_a_human(self):
        state = "development.fix_needed"
        edge = lc.find_edge(state, "exhaust_task_total")
        self.assertEqual(edge.target, "development.waiting_human")
        self.assertEqual(edge.transition.guard, (lc.TASK_TOTAL_EXHAUSTED,))
        self.assertEqual(edge.transition.effects.sets,
                         ("pending_human_action=task_budget_exhausted",
                          f"{lc.PENDING_COUNTER}=task_total"))
        for text in ("number of task allocations spent", "`/upstreaming resume`",
                     "`/upstreaming park`"):
            self.assertIn(text, edge.transition.description)
        resume = lc.find_edge(edge.target, "resume_development")
        self.assertTrue(lc._admits(resume.transition, "task_budget_exhausted"))
        self.assertIn("task_total", resume.transition.effects.restarts)
        self.assertEqual(resume.target, state)
        self.assertEqual(lc.find_edge(edge.target, "park_contribution").target, "parked.idle")
        repair = lc.find_edge(state, "exhaust_failed_tasks")
        self.assertEqual(repair.target, "development.waiting_human")
        self.assertEqual(lc.exhausted_budgets(repair), ["failed_tasks"])
        self.assertIn(lc.FAILED_TASKS_EXHAUSTED, repair.transition.guard)
        self.assertIn(lc.TASK_TOTAL_REMAINS, repair.transition.guard)
        self.assertEqual([(e.source, e.verb, e.target) for e in lc.exhaustion_edges("task_total")
                          if lc.state_phase(e.source) == "development"],
                         [("development.agent_running", "exhaust_failed_tasks",
                           "development.waiting_human"),
                          (state, "exhaust_task_total", "development.waiting_human")])
        self.assertFalse([e for e in lc.exhaustion_edges("task_total")
                          if lc.LIFECYCLE[e.target].kind != "human_wait"])

    def test_transitions_of_a_state_in_which_task_is_due_are_mutually_exclusive(self):
        self.assertEqual([e.verb for e in lc.due_task_edges("development.fix_needed")],
                         ["request_patch", "request_repair",
                          "exhaust_failed_tasks", "exhaust_task_total",
                          "open_development_pr"])
        for state in ("planning.idle", "development.fix_needed", "upstream_review.fix_needed"):
            edges = lc.due_task_edges(state)
            self.assertGreater(len(edges), 1, state)
            for a in edges:
                for b in edges:
                    self.assertEqual(lc.excluded(a.transition, b.transition), a is not b,
                                     (state, a.verb, b.verb))
        for verb in ("request_patch", "request_repair", "exhaust_failed_tasks"):
            self.assertIn(lc.TASK_TOTAL_REMAINS,
                          lc.find_edge("development.fix_needed", verb).transition.guard)

    def test_first_patch_after_a_rejected_proposal(self):
        patch = lc.find_edge("development.fix_needed", "request_patch").transition
        self.assertEqual(patch.charges, ("task_total",))
        self.assertIn(lc.NO_FAILING_JOB, patch.guard)
        self.assertIn(lc.FAILED_TASKS_REMAINS, patch.guard)
        self.assertNotIn("feedback", " ".join(
            lc.find_edge("development.agent_running", "reject_patch_proposal").transition.effects.sets))

    def test_test_reruns_are_bounded_per_head(self):
        budget = lc.BUDGETS["test_reruns"]
        self.assertEqual(budget.policy_key, "retries.test_reruns")
        self.assertFalse(budget.infrastructure)
        self.assertIn("head", budget.counter)
        # One count for every rerun on the head: the rerun a repair worker
        # asks for and the rerun of interrupted jobs.
        self.assertIn("a repair worker asks", budget.unit)
        self.assertIn("cancelled or lost their runner", budget.unit)
        self.assertEqual(lc.exhausted_budgets(
            lc.find_edge("development.agent_running", "reject_patch_proposal")), ["test_reruns"])
        for ci, wait, verb in (
                ("development.waiting_ci", "development.waiting_human", "resume_ci"),
                (lc.SUBMISSION_PREPARING, "handoff.waiting_human", "resume_handoff")):
            self.assertEqual(lc.find_edge(ci, "rerun_interrupted_ci").transition.charges,
                             ("test_reruns",))
            exhausted = lc.find_edge(ci, "exhaust_test_reruns")
            self.assertEqual(exhausted.target, wait)
            self.assertIn("pending_human_action=ci_interrupted", exhausted.transition.effects.sets)
            self.assertIn("pending_human_action.counter=test_reruns",
                          exhausted.transition.effects.sets)
            resume = lc.find_edge(wait, verb)
            self.assertEqual(resume.target, ci)
            self.assertIn("test_reruns", resume.transition.effects.restarts)
            self.assertTrue(lc._admits(resume.transition, "ci_interrupted"))
        self.assertEqual(lc.budget_limit("test_reruns", POLICY), 2)

    def test_admission_override_applies_against_park_only(self):
        state = "planning.agent_running"
        for verb in ("admit_development",):
            self.assertIn("verified plan decision develop, or verified plan decision park and "
                          "a recorded admission_override", lc.find_edge(state, verb).transition.guard)
        self.assertIn("no admission_override recorded",
                      lc.find_edge(state, "park_planning").transition.guard)
        close = lc.find_edge(state, "close_planning").transition
        self.assertEqual(close.guard, ("verified plan decision close", lc.CLOSE_CONFIRMED))
        self.assertIn("not applied", close.description)
        reject = lc.find_edge(state, "reject_plan").transition
        self.assertEqual(reject.guard[0], lc.PLAN_REJECTED)
        self.assertIn("PyPI does not confirm a decision close", lc.PLAN_REJECTED)

    def test_the_plan_contract_admits_every_decision_the_fold_takes(self):
        # The contract, the planner's instructions, and the fold name
        # the same decisions: a decision the fold takes is never refused by
        # the research gate before it reaches the reconciler.
        contract = json.loads((ROOT / "schemas" / "plan.schema.json").read_text())
        decisions = contract["properties"]["proposal"]["properties"]["decision"]["enum"]
        self.assertEqual(tuple(decisions), tick_module.PLAN_DECISIONS)
        prompt = (ROOT / ".github" / "workflows" / "planner.md").read_text()
        for decision in tick_module.PLAN_DECISIONS:
            self.assertIn(f"`{decision}`", prompt)
        self.assertIn("rejects a\n  `close` that PyPI does not confirm", prompt)

    def test_budgets_name_policy_keys_and_reachable_exhaustion(self):
        charged = set()
        for e in lc.table_edges():
            for name in e.transition.charges:
                charged.add(name)
                self.assertIn(name, lc.BUDGETS, (e.source, e.verb))
                budget = lc.BUDGETS[name]
                self.assertIsInstance(policy_value(budget.policy_key), int, budget.policy_key)
                self.assertGreater(lc.budget_limit(name, POLICY), 0, name)
                exhaustion = [x for x in lc.exhaustion_edges(name) if x.source in (e.source, e.target)]
                self.assertTrue(exhaustion, (e.source, e.verb, name))
        # A failed call of an effect takes no row: `github_failures` is also
        # counted beside the table, and its exhaustion is one verb.
        self.assertEqual(lc.BESIDE_BUDGETS, {"github_failures"})
        self.assertEqual(charged, set(lc.BUDGETS))
        for name in lc.BESIDE_BUDGETS:
            self.assertEqual({(e.source, e.verb) for e in lc.exhaustion_edges(name)},
                             {(state, "exhaust_github_failures") for state in (
                                 "queued.idle", "queued.provisioning", "planning.idle",
                                 "development.agent_running", "development.waiting_ci",
                                 "development.fix_needed", lc.SUBMISSION_PREPARING,
                                 "upstream_review.fix_needed")})

    def test_budget_table(self):
        self.assertEqual({name: b.policy_key for name, b in lc.BUDGETS.items()}, {
            "task_total": "retries.max_tasks_per_contribution",
            "failed_tasks": "retries.failed_tasks",
            "test_reruns": "retries.test_reruns",
            "github_failures": "retries.github_failures",
        })
        # The policy holds the four limits and the retry window of failed
        # reads, and nothing else.
        self.assertEqual(set(POLICY["retries"]),
                         {b.policy_key.partition(".")[2] for b in lc.BUDGETS.values()}
                         | {lc.SOURCE_READS_MINUTES_KEY.partition(".")[2]})
        self.assertEqual({name for name, b in lc.BUDGETS.items() if b.infrastructure},
                         {"github_failures"})
        self.assertEqual(policy_value("retries.github_failures"), 3)
        self.assertEqual(policy_value("retries.test_reruns"), 2)
        self.assertEqual(policy_value(lc.SOURCE_READS_MINUTES_KEY), 60)
        # The base branch is needed in each state of `BASE_BRANCH_WAITS`; its
        # wait is that of the phase.
        for state, wait in lc.BASE_BRANCH_WAITS.items():
            edge = lc.find_edge(state, "require_base_branch")
            self.assertEqual(edge.target, wait)
            self.assertEqual(lc.state_phase(wait), lc.state_phase(state))
        self.assertEqual(policy_value("retries.failed_tasks"), 3)
        self.assertGreater(policy_value("retries.max_tasks_per_contribution"), 12)
        for name, b in lc.BUDGETS.items():
            if not b.infrastructure:
                continue
            for x in lc.exhaustion_edges(name):
                self.assertEqual(lc.LIFECYCLE[x.target].kind, "human_wait", (name, x.source))
                self.assertEqual(lc.state_phase(x.target), lc.state_phase(x.source), (name, x.source))
        for e in lc.table_edges():
            if lc.exhausted_budgets(e) and e.verb.startswith("exhaust_"):
                self.assertEqual(e.target, f"{lc.state_phase(e.source)}.waiting_human")

    def test_one_flag_with_reason_and_setter(self):
        self.assertEqual(set(lc.FLAGS), {"paused"})
        flag = lc.FLAGS["paused"]
        self.assertEqual(set(flag.set_by), {"pause", "pause_on_identity_change",
                                            "pause_on_processing_error"})
        self.assertNotIn("a reason is given", flag.set_by["pause"].guard)
        self.assertIn("paused_reason=upstream_identity_changed",
                      flag.set_by["pause_on_identity_change"].effects.sets)
        self.assertNotIn("/upstreaming block", gen.render_index())
        for verb, t in flag.set_by.items():
            fields = {f.split("=")[0] for f in t.effects.sets}
            # Only the stop after a processing error records the version of
            # the pipeline code, which its automatic resume reads.
            commit = {"paused_at_commit"} if verb == "pause_on_processing_error" else set()
            self.assertEqual(fields, {"paused", "paused_at", "paused_reason", "paused_by"}
                             | commit)
            self.assertEqual(t.effects.task, "clear")
        for t in flag.cleared_by.values():
            self.assertEqual(t.trigger, lc.Trigger.COMMAND)
            self.assertEqual(t.effects.revision, "bump")
        self.assertEqual(set(flag.variants), {"resume_pause"})
        self.assertEqual(flag.variants["resume_pause"].trigger, lc.Trigger.TICK)
        self.assertEqual(flag.variants["resume_pause"].effects,
                         flag.cleared_by["resume_pause"].effects)
        self.assertEqual(set(flag.mask), set(lc.Trigger))
        self.assertEqual(lc.resolve_node("development.agent_running", "pause")[1],
                         "development.fix_needed+paused")
        self.assertEqual(lc.resolve_node("planning.agent_running", "pause")[1],
                         "planning.idle+paused")
        self.assertEqual(lc.resolve_node("upstream_review.agent_running", "pause")[1],
                         "upstream_review.fix_needed+paused")
        self.assertEqual(lc.resolve_node("development.waiting_human+paused", "resume_pause")[1],
                         "development.waiting_human")

    def test_existing_constants_agree_with_the_table(self):
        writes = {lc.state_phase(s) for s, spec in lc.LIFECYCLE.items() if spec.writes}
        self.assertEqual(writes, set(lc.WRITE_PHASES))
        phase, activity = lc.INITIAL_STATE.split(".")
        record = helpers.contribution(phase=lc.state_phase(lc.INITIAL_STATE))
        fresh = lc.new_contribution(
            contribution_id=record["contribution_id"], project_id=record["project_id"],
            issue=record["tracking_issue"], upstream=record["upstream"]["full_name"],
            distributions=record["distributions"], base_ref=None, policy_id="test", now=helpers.NOW)
        record = fresh
        self.assertEqual((record["phase"], record["activity"]), (phase, activity))

    def test_the_exhaustion_of_a_row_is_declared_not_read_from_its_guards(self):
        edge = lc.find_edge("queued.idle", "exhaust_github_failures")
        reworded = dataclasses.replace(edge.transition,
                                       guard=("reads kept failing",) + edge.transition.guard[1:])
        self.assertEqual(lc.exhausted_budgets(edge._replace(transition=reworded)),
                         ["github_failures"])
        undeclared = dataclasses.replace(edge.transition, exhausts=())
        self.assertEqual(lc.exhausted_budgets(edge._replace(transition=undeclared)), [])
        self.assertEqual(lc.exhausted_budgets(lc.find_edge("queued.idle", "require_base_branch")),
                         [])

    def test_table_is_a_definition_without_annotations(self):
        source = (ROOT / "pipeline/lifecycle.py").read_text()
        table = source[source.index("# Lifecycle table"):]
        for pattern in (r"\bplan (?:section|step|\d)", r"\bgap\b", r"\b\w+\.py:\d+", r"\bstatus\b", r"\bimplemented\b"):
            self.assertIsNone(re.search(pattern, table, re.IGNORECASE), pattern)


def _with_state(key: str, **changes) -> dict:
    return {key: dataclasses.replace(lc.LIFECYCLE[key], **changes)}


class TestConsistencyCheckViolations(unittest.TestCase):
    """The check reports each kind of inconsistency with a message naming it."""

    def problems(self, states: dict) -> list[str]:
        with mock.patch.dict(lc.LIFECYCLE, states):
            return lc.check_table(POLICY)

    def with_row(self, state: str, verb: str, target: str | None = None, **changes) -> dict:
        """The table with one row replaced or added (``target``) or changed."""
        transitions = dict(lc.LIFECYCLE[state].transitions)
        if target is not None:
            edge = [e for e in lc.state_edges(state) if e.verb == verb]
            old = edge[0].transition if edge else lc.Transition(lc.Trigger.TICK, None, (lc.ALWAYS,))
            transitions = {k: v for k, v in transitions.items() if k[0] != verb}
            transitions[(verb, target)] = dataclasses.replace(old, **changes)
        else:
            key = next(k for k in transitions if k[0] == verb)
            transitions[key] = dataclasses.replace(transitions[key], **changes)
        return _with_state(state, transitions=transitions)

    def test_a_declared_exhaustion_of_another_budget(self):
        self.assertReports(
            self.with_row("queued.idle", "require_base_branch", exhausts=("task_total",)),
            "queued.idle --require_base_branch--> queued.waiting_human: declares the "
            "exhaustion of 'task_total', which does not name 'require_base_branch'")

    def test_work_allocation_without_task_total(self):
        self.assertReports(
            self.with_row("development.fix_needed", "request_patch", charges=()),
            "development.fix_needed --request_patch--> development.agent_running: allocates a task "
            "without charging 'task_total'")

    def test_a_row_that_ends_the_contribution_without_clearing_the_flag(self):
        edge = lc.find_edge("parked.idle", "abandon")
        self.assertReports(
            self.with_row("parked.idle", "abandon", effects=dataclasses.replace(
                edge.transition.effects, clears=())),
            "parked.idle --abandon--> closed.idle: ends the contribution without clearing paused",
            "parked.idle --abandon--> closed.idle: ends the contribution without clearing "
            "paused_by")

    def test_a_row_that_clears_the_pending_action_of_a_human_wait(self):
        edge = lc.find_edge("queued.provisioning", "require_provisioning_intervention")
        self.assertReports(
            self.with_row("queued.provisioning", "require_provisioning_intervention",
                          effects=dataclasses.replace(edge.transition.effects, sets=(),
                                                      clears=("pending_human_action",))),
            "queued.provisioning --require_provisioning_intervention--> "
            "queued.waiting_human: clears pending_human_action in a human wait without "
            "setting it")

    def test_no_head_row_while_task_runs(self):
        # A fork head that moves while a task is requested is recorded from
        # `development.fix_needed` once the stale Result is replanned.
        for key, state in lc.LIFECYCLE.items():
            if state.kind == "running":
                with self.subTest(state=key):
                    self.assertNotIn("record_head_change", {v for v, _ in state.transitions})

    def test_resume_without_bump_and_bump_without_reason(self):
        edge = lc.find_edge("handoff.waiting_human", "resume_handoff")
        self.assertReports(
            self.with_row("handoff.waiting_human", "resume_handoff",
                          effects=dataclasses.replace(edge.transition.effects, revision="keep")),
            "resume_handoff--> handoff.preparing: the revision rule "
            "requires a revision bump")
        edge = lc.find_edge("queued.provisioning", "provision_fork")
        self.assertReports(
            self.with_row("queued.provisioning", "provision_fork",
                          effects=dataclasses.replace(edge.transition.effects, revision="bump")),
            "provision_fork--> planning.idle: bumps the revision although")

    def test_fourth_exit_from_the_locked_wait(self):
        self.assertReports(
            self.with_row("handoff.waiting_upstream_pr", "record_audit_observation",
                          "development.waiting_ci"),
            "handoff.waiting_upstream_pr: exits", "differ from the 4 allowed exits")

    def test_automatic_park_from_upstream_review(self):
        self.assertReports(
            self.with_row("upstream_review.fix_needed", "exhaust_failed_tasks", "parked.idle",
                          effects=lc.Effects(sets=("parked_reason", "previous_phase"))),
            "ends the generation from upstream_review without a command",
            "exhaustion of 'failed_tasks' in upstream_review must lead to its human wait")

    def test_infrastructure_exhaustion_that_parks(self):
        self.assertReports(
            self.with_row("development.fix_needed", "exhaust_github_failures", "parked.idle",
                          effects=lc.Effects(sets=("parked_reason", "previous_phase"))),
            "exhaustion of infrastructure budget 'github_failures' must lead to a human wait "
            "of the same phase")

    def test_missing_rule_rows(self):
        transitions = {k: v for k, v in lc.LIFECYCLE["handoff.awaiting_submission"].transitions.items()
                       if k[0] not in ("record_reminder", "record_late_effect")}
        self.assertReports(
            _with_state("handoff.awaiting_submission", transitions=transitions),
            "handoff.awaiting_submission: gate state without record_reminder",
            "rule record_reminder: applies in handoff.awaiting_submission but the table has no such row",
            "rule record_late_effect: applies in handoff.awaiting_submission but the table has no such row")

    def test_planning_again_without_the_refresh_command(self):
        # A tick row that leads to `queued.idle`.
        self.assertReports(
            self.with_row("development.fix_needed", "exhaust_failed_tasks", "queued.idle"),
            "development.fix_needed --exhaust_failed_tasks--> queued.idle: planning runs "
            "again only by `/upstreaming refresh`")
        # A resume that records a refresh.
        edge = lc.find_edge("development.waiting_human", "resume_development")
        effects = dataclasses.replace(edge.transition.effects,
                                      sets=(*edge.transition.effects.sets, "refresh"))
        self.assertReports(
            self.with_row("development.waiting_human", "resume_development", effects=effects),
            "development.waiting_human --resume_development--> development.fix_needed: "
            "planning runs again only by `/upstreaming refresh`")
        self.assertFalse([p for p in lc.check_table(POLICY) if "planning runs again" in p])

    def test_reminder_row_beside_the_rule(self):
        rule = lc.RULES["record_reminder"].transition
        self.assertReports(
            self.with_row("handoff.waiting_upstream_pr", "record_reminder", lc.SELF,
                          description="own row"),
            "handoff.waiting_upstream_pr --record_reminder-->: a reminder row beside the rule")
        self.assertIs(lc.find_edge("handoff.waiting_upstream_pr", "record_reminder").transition, rule)

    def test_resumes_of_a_wait_that_overlap_or_leave_a_gap(self):
        # The wait of the handoff has one resume, which no pending action
        # selects: the waits with several are those of the other phases.
        edge = lc.find_edge("upstream_review.waiting_human", "resume_upstream_review")
        guard = tuple(lc.pending_is("task_failed") if g in lc.PENDING_GUARDS else g
                      for g in edge.transition.guard)
        self.assertReports(
            self.with_row("upstream_review.waiting_human", "resume_upstream_review", guard=guard),
            "upstream_review.waiting_human: several resumes apply when pending_human_action is "
            "task_failed",
            "upstream_review.waiting_human: not exactly one resume applies when "
            "pending_human_action is answer_reviewer")
        count = len([e for e in lc.state_edges("development.waiting_human")
                     if e.transition.command == lc.RESUME and not lc.is_rule_row(e)])
        self.assertEqual(count, 2)
        self.assertReports(
            self.with_row("development.waiting_human", "resume_ci",
                          guard=tuple(g for g in lc.find_edge(
                              "development.waiting_human", "resume_ci").transition.guard
                              if g not in lc.PENDING_GUARDS)),
            f"one of {count} resumes of the wait, so exactly one pending-action guard is required")
        # A second resume of the handoff wait must be told from the first.
        self.assertReports(
            self.with_row("handoff.waiting_human", "resume_ci", lc.SUBMISSION_PREPARING,
                          trigger=lc.Trigger.COMMAND, command=lc.RESUME,
                          guard=(lc.EXACT_REVISION,),
                          effects=lc.find_edge("handoff.waiting_human",
                                               "resume_handoff").transition.effects),
            "resumes of the wait, so exactly one pending-action guard is required")
        self.assertReports(
            self.with_row("development.waiting_ci", "exhaust_test_reruns",
                          effects=lc.Effects(sets=("pending_human_action",))),
            "development.waiting_human: entered without naming the pending action")
        edge = lc.find_edge("upstream_review.waiting_human", "resume_upstream_review")
        guard = tuple(lc.pending_is("pr_closed_unmerged") if g in lc.PENDING_GUARDS else g
                      for g in edge.transition.guard)
        self.assertReports(
            self.with_row("upstream_review.waiting_human", "resume_upstream_review", guard=guard),
            "upstream_review.waiting_human: not exactly one resume applies when "
            "pending_human_action is answer_reviewer")

    def test_transitions_that_can_apply_together_where_task_is_due(self):
        edge = lc.find_edge("development.fix_needed", "exhaust_failed_tasks")
        guard = tuple(g for g in edge.transition.guard if g != lc.TASK_TOTAL_REMAINS)
        self.assertReports(
            self.with_row("development.fix_needed", "exhaust_failed_tasks", guard=guard),
            "development.fix_needed: exhaust_failed_tasks and exhaust_task_total can apply "
            "together; their guards are not exclusive")
        self.assertReports(
            self.with_row("development.fix_needed", "exhaust_task_total", "parked.idle",
                          effects=lc.Effects(sets=("parked_reason", "previous_phase"))),
            "development.fix_needed --exhaust_task_total--> parked.idle: exhaustion of "
            "task_total where a task is due is exhaust_task_total, guarded by nothing else, and "
            "leads to a human wait")

    def test_exhaustion_without_a_counter_or_a_restart(self):
        self.assertReports(
            self.with_row("planning.idle", "exhaust_task_total",
                          effects=lc.Effects(sets=("pending_human_action=task_budget_exhausted",))),
            "planning.idle --exhaust_task_total--> planning.waiting_human: exhaustion "
            "that leads to a human wait without pending_human_action.counter")
        edge = lc.find_edge("upstream_review.waiting_human", "resume_upstream_revision")
        self.assertReports(
            self.with_row("upstream_review.waiting_human", "resume_upstream_revision",
                          effects=dataclasses.replace(edge.transition.effects,
                                                      restarts=("task_total", "github_failures"))),
            "upstream_review.waiting_human --resume_upstream_revision--> "
            "upstream_review.fix_needed: does not start 'failed_tasks' again")
        edge = lc.find_edge("handoff.waiting_human", "resume_handoff")
        self.assertReports(
            self.with_row("handoff.waiting_human", "resume_handoff",
                          effects=dataclasses.replace(edge.transition.effects, restarts=tuple(
                              r for r in edge.transition.effects.restarts
                              if r != "test_reruns"))),
            "handoff.waiting_human --resume_handoff--> handoff.preparing: does not start "
            "'test_reruns' again")
        edge = lc.find_edge("development.waiting_human", "resume_ci")
        self.assertReports(
            self.with_row("development.waiting_human", "resume_ci",
                          effects=dataclasses.replace(edge.transition.effects,
                                                      restarts=("test_reruns", "task_total"))),
            "starts 'task_total' again, but no exhaustion of it names its counter")
        self.assertReports(
            self.with_row(lc.SUBMISSION_PREPARING, "exhaust_github_failures",
                          effects=lc.Effects(sets=("pending_human_action=upstream_branch_failed",))),
            "exhaustion that leads to a human wait without pending_human_action.counter")
        self.assertReports(
            self.with_row("development.agent_running", "exhaust_failed_tasks", description=""),
            "pending_human_action.counter names no counter, so the description must state")

    def test_budget_table_violations(self):
        policy = json.loads(json.dumps(POLICY))
        del policy["retries"]["failed_tasks"]
        del policy["retries"]["source_unavailable_minutes"]
        del policy["human_sla_business_days"]["reminder"]
        problems = lc.check_table(policy)
        self.assertIn("budget failed_tasks: policy.yaml has no integer retries.failed_tasks", problems)
        self.assertIn("budget github_failures: policy.yaml has no integer "
                      "retries.source_unavailable_minutes", problems)
        self.assertIn("policy.yaml has no integer human_sla_business_days.reminder", problems)
        policy = json.loads(json.dumps(POLICY))
        policy["retries"]["test_reruns"] = 0
        policy["retries"]["source_unavailable_minutes"] = 0
        problems = lc.check_table(policy)
        self.assertIn("budget test_reruns: limit 0 is not positive", problems)
        self.assertIn("budget github_failures: retries.source_unavailable_minutes is not positive",
                      problems)
        # Every budget is charged by a transition and has its exhaustion verb.
        edge = lc.find_edge("development.waiting_ci", "rerun_interrupted_ci")
        with mock.patch.dict(lc.BUDGETS, {"spare": dataclasses.replace(
                lc.BUDGETS["test_reruns"], exhaustion_verbs=("exhaust_spare",))}):
            problems = lc.check_table(POLICY)
        self.assertIn("budget spare: no transition charges it", problems)
        self.assertIn("budget spare: no transition 'exhaust_spare' declares its exhaustion", problems)
        self.assertReports(
            self.with_row("development.waiting_ci", "exhaust_test_reruns", charges=("test_reruns",)),
            "development.waiting_ci --exhaust_test_reruns--> development.waiting_human: "
            "exhaustion charges 'test_reruns'")
        self.assertIn("test_reruns", edge.transition.charges)

    def test_flag_violations(self):
        flag = lc.FLAGS["paused"]
        clear = dataclasses.replace(flag.cleared_by["resume_pause"],
                                    effects=lc.Effects(clears=("paused",)))
        broken = dataclasses.replace(flag, cleared_by={"resume_pause": clear}, set_moves={})
        with mock.patch.dict(lc.FLAGS, {"paused": broken}):
            problems = lc.check_table(POLICY)
        self.assertTrue(any("flag paused resume_pause: a resume must bump the revision" in p
                            for p in problems), problems)
        self.assertTrue(any("flag paused: set_moves" in p for p in problems), problems)
        stop = flag.set_by["pause_on_identity_change"]
        sets = tuple(s.split("=")[0] if s.startswith("paused_reason") else s for s in stop.effects.sets)
        broken = dataclasses.replace(flag, set_by={
            **flag.set_by,
            "pause_on_identity_change": dataclasses.replace(
                stop, effects=dataclasses.replace(stop.effects, sets=sets))})
        with mock.patch.dict(lc.FLAGS, {"paused": broken}):
            problems = lc.check_table(POLICY)
        self.assertIn("flag paused pause_on_identity_change: a stop set by the controller must "
                      "record its reason", problems)

    def test_processing_error_stop_is_checked(self):
        flag = lc.FLAGS["paused"]
        stop = flag.set_by["pause_on_processing_error"]
        self.assertEqual((stop.trigger, stop.command), (lc.Trigger.TICK, None))
        self.assertEqual(stop.guard, (lc.NOT_PAUSED, "not terminal", lc.PROCESSING_ERROR))
        self.assertEqual(stop.effects, lc.Effects(
            task="clear", sets=("paused", "paused_at", "paused_reason", "paused_by=controller",
                            "paused_at_commit"),
            clears=()))
        self.assertEqual(lc.CALLER_REASONS, ("pause_on_processing_error",))

        def problems_with(**changes):
            broken = dataclasses.replace(flag, set_by={
                **flag.set_by, "pause_on_processing_error": dataclasses.replace(stop, **changes)})
            with mock.patch.dict(lc.FLAGS, {"paused": broken}):
                return lc.check_table(POLICY)

        where = "flag paused pause_on_processing_error"
        by_human = dataclasses.replace(stop.effects, sets=(
            "paused", "paused_at", "paused_reason", "paused_by=human"))
        self.assertIn(f"{where}: does not set paused_by=controller",
                      problems_with(effects=by_human))
        named = dataclasses.replace(stop.effects, sets=(
            "paused", "paused_at", "paused_reason=error", "paused_by=controller"))
        self.assertTrue(any(p.startswith(f"{where}: a stop whose reason the caller states")
                            for p in problems_with(effects=named)))
        bumped = dataclasses.replace(stop.effects, revision="bump")
        self.assertIn(f"{where}: a stop must not bump the revision",
                      problems_with(effects=bumped))
        self.assertIn(f"{where}: sets the flag without the guard {lc.NOT_PAUSED!r}",
                      problems_with(guard=("not terminal", lc.PROCESSING_ERROR)))
        removed = dataclasses.replace(flag, set_by={
            v: t for v, t in flag.set_by.items() if v != "pause_on_processing_error"})
        with mock.patch.dict(lc.FLAGS, {"paused": removed}):
            self.assertIn("flag paused: pause_on_processing_error is not a set verb",
                          lc.check_table(POLICY))

    def assertReports(self, states: dict, *fragments: str) -> None:
        problems = self.problems(states)
        for fragment in fragments:
            self.assertTrue(any(fragment in p for p in problems), (fragment, problems))

    def test_one_verb_from_a_state_leads_to_two_targets(self):
        transitions = dict(lc.LIFECYCLE["development.waiting_ci"].transitions)
        transitions[("record_ci_failure", "development.waiting_human")] = lc.Transition(
            lc.Trigger.OBSERVATION, None, ("an executed blocking failure",),
            lc.Effects(sets=("pending_human_action",)))
        self.assertReports(
            _with_state("development.waiting_ci", transitions=transitions),
            "development.waiting_ci --record_ci_failure-->: the verb leads to 2 targets "
            "(development.fix_needed, development.waiting_human)")

    def test_several_verbs_may_lead_to_the_same_target(self):
        targets = [e.target for e in lc.state_edges("development.waiting_ci")]
        self.assertGreater(targets.count("development.fix_needed"), 1)
        self.assertGreater(targets.count("development.waiting_ci"), 1)
        self.assertEqual(lc.check_table(POLICY), [])

    def test_unknown_target(self):
        transitions = {("go", "nowhere.idle"): lc.Transition(lc.Trigger.TICK, None, (lc.ALWAYS,))}
        self.assertReports(_with_state("queued.idle", transitions=transitions),
                           "queued.idle --go--> nowhere.idle: target is not a table state")

    def test_dead_end_that_is_not_an_end_state(self):
        self.assertReports(_with_state("parked.idle", transitions={}),
                           "parked.idle: not an end state but no transition leaves it")

    def test_end_state_with_exits(self):
        transitions = {("reopen", "queued.idle"): lc.Transition(
            lc.Trigger.COMMAND, "/upstreaming reopen", ("exact revision",))}
        self.assertReports(_with_state("closed.idle", transitions=transitions),
                           "closed.idle: end state has outgoing transitions")
        self.assertEqual(self.problems({}), [])

    def test_state_that_cannot_reach_an_end_state(self):
        loop = {("go", "release_wait.waiting_human"): lc.Transition(
            lc.Trigger.OBSERVATION, None, ("release evidence needs operator action",),
            lc.Effects(sets=("pending_human_action",)))}
        back = {("resume_release_observation", "release_wait.idle"): lc.Transition(
            lc.Trigger.COMMAND, lc.RESUME, ("exact revision",))}
        self.assertReports(
            {**_with_state("release_wait.idle", transitions=loop),
             **_with_state("release_wait.waiting_human", transitions=back)},
            "release_wait.idle: no end state is reachable from this state",
            "released.idle: end state is not reachable")

    def test_empty_guard_and_missing_command(self):
        transitions = dict(lc.LIFECYCLE["queued.idle"].transitions)
        transitions[("begin_provisioning", "queued.provisioning")] = lc.Transition(lc.Trigger.TICK)
        transitions[("withdraw_request", "closed.idle")] = lc.Transition(
            lc.Trigger.COMMAND, None, ("any revision, current or stale",))
        self.assertReports(
            _with_state("queued.idle", transitions=transitions),
            "queued.idle --begin_provisioning--> queued.provisioning: empty guard",
            "queued.idle --withdraw_request--> closed.idle: command trigger without")

    def test_unknown_budget_and_missing_revision_bump(self):
        transitions = dict(lc.LIFECYCLE["development.waiting_ci"].transitions)
        transitions[("record_actionable_review", "development.fix_needed")] = lc.Transition(
            lc.Trigger.OBSERVATION, None, ("authorized actionable review feedback",),
            lc.Effects(sets=("pending_feedback_evidence_ids",)), ("review_rounds",))
        self.assertReports(
            _with_state("development.waiting_ci", transitions=transitions),
            "charges unknown budget 'review_rounds'",
            "record_actionable_review--> development.fix_needed: the revision rule requires a "
            "revision bump")


class TestDiagrams(unittest.TestCase):
    def test_diagrams_draw_only_table_entries_and_cover_the_table(self):
        drawn_edges, drawn_states, drawn_verbs, rules = set(), set(), set(), []
        for section in lc.DIAGRAM_SECTIONS:
            for d in section.diagrams:
                for node in d.nodes:
                    self.assertIn(node.partition("+")[0], lc.LIFECYCLE, d.title)
                drawn_states.update(n.partition("+")[0] for n in d.nodes)
                for node in (d.start, *d.ends):
                    if node:
                        self.assertIn(node, d.nodes, d.title)
                if d.rule:
                    rules.append(d.rule)
                    self.assertEqual(d.edges, (), d.title)
                for source, verb in d.edges:
                    _t, target = lc.resolve_node(source, verb)
                    self.assertIn(target, d.nodes, (d.title, source, verb))
                    drawn_edges.add((source, verb, target))
                    drawn_verbs.add(verb)
        self.assertEqual(drawn_states, set(lc.LIFECYCLE))
        own_rows = {(e.source, e.verb, e.target) for e in lc.table_edges() if not lc.is_rule_row(e)}
        self.assertLessEqual(own_rows, drawn_edges)
        self.assertEqual(sorted(rules), sorted(lc.RULES))
        for flag in lc.FLAGS.values():
            self.assertLessEqual({*flag.set_by, *flag.cleared_by}, drawn_verbs)

    def test_rule_rows_do_not_flood_the_diagrams(self):
        index = gen.render_index()
        self.assertEqual(index.count("|record_late_effect|"), 2)
        self.assertLess(index.count("|park_contribution<br/>"), 8)
        self.assertIn('any["every state"]', index)

    def test_overview_diagram_structure_matches_the_table(self):
        index = gen.render_index()
        block = index.split("```mermaid\n", 1)[1].split("\n```", 1)[0]
        phases, node_state, edges = [], {}, []
        current = None
        for line in block.splitlines():
            line = line.strip()
            if m := re.fullmatch(r'subgraph (\w+)\["(\w+)"\]', line):
                self.assertEqual(m[1], m[2])
                current = m[1]
                phases.append(current)
            elif line == "end":
                current = None
            elif m := re.fullmatch(r'(\w+)\["([\w.]+)"\]', line):
                self.assertEqual(lc.state_phase(m[2]), current, m[2])
                self.assertEqual(m[1], gen.node_id(m[2]))
                node_state[m[1]] = m[2]
            elif m := re.fullmatch(r"(\w+) -->\|([^|]+)\| (\w+)", line):
                edges.append((m[1], m[2].split("<br/>")[0], m[3]))
        self.assertEqual(set(phases), {lc.state_phase(s) for s in lc.LIFECYCLE})
        self.assertEqual(len(phases), len(set(phases)))
        for source, verb, target in edges:
            if source.startswith("start_"):
                self.assertEqual((verb, node_state[target]), (lc.INITIAL_VERB, lc.INITIAL_STATE))
                continue
            state = node_state[source]
            self.assertEqual(lc.find_edge(state, verb).target, node_state[target], (state, verb))
        self.assertGreater(len(edges), 40)

    def test_decisions_are_settled_and_open_items_are_listed(self):
        self.assertEqual(len(DECISIONS), 24)
        for d in (*DECISIONS, *FURTHER_CHANGES):
            self.assertTrue(d.text and not d.options and not d.candidates, d.title)
            self.assertTrue(d.highlighted, d.title)
        self.assertEqual(len(SETTLED_OPEN_ITEMS), 52)
        self.assertEqual(OPEN_ITEMS, ())
        for d in SETTLED_OPEN_ITEMS:
            self.assertTrue(d.text and d.highlighted and not d.options and not d.candidates, d.title)
        for d in OPEN_ITEMS:
            self.assertGreaterEqual(len(d.options), 2, d.title)
        page = gen.render_decisions()
        self.assertIn("Current lifecycle behavior is authoritative only in `pipeline/lifecycle.py`.", page)
        for number, d in enumerate(DECISIONS, 1):
            self.assertIn(f"- {number}. {d.title}", page)
        for number, d in enumerate(SETTLED_OPEN_ITEMS, 1):
            self.assertIn(f"- O{number}. {d.title}", page)
        for number, d in enumerate(OPEN_ITEMS, len(SETTLED_OPEN_ITEMS) + 1):
            self.assertIn(f"- O{number}. {d.title}", page)
        open_section = page.split("## Open items", 1)[1].split("## Settled decision index", 1)[0]
        self.assertEqual("No item is open." in open_section, not OPEN_ITEMS)
        with mock.patch.object(gen, "OPEN_ITEMS", ()):
            self.assertIn("No item is open.", gen.render_decisions())

    def test_decision_slices_use_table_entries(self):
        for d in (*DECISIONS, *FURTHER_CHANGES, *SETTLED_OPEN_ITEMS, *OPEN_ITEMS):
            states = {n.partition("+")[0] for n in d.nodes}
            self.assertLessEqual(len(states), 6, d.title)
            for source, verb in d.edges:
                self.assertIn(source, d.nodes, d.title)
                _t, target = lc.resolve_node(source, verb)
                self.assertIn(target, d.nodes, (d.title, source, verb))
            for edge in d.highlighted:
                self.assertIn(edge, d.edges, d.title)
            for c in d.candidates:
                self.assertIn(c.source, d.nodes, d.title)
                self.assertIn(c.target, d.nodes, d.title)
                self.assertIn(c.option, {letter for letter, _ in d.options}, d.title)
            proposed = {s for s in states if s not in lc.LIFECYCLE}
            used = {c.target for c in d.candidates} | {c.source for c in d.candidates}
            self.assertLessEqual(proposed, {n.partition("+")[0] for n in used}, d.title)


class TestGeneratedDocs(unittest.TestCase):
    def test_committed_pages_match_the_table(self):
        for path, text in gen.render(POLICY).items():
            self.assertEqual((ROOT / path).read_text(), text,
                             f"{path} is stale; run python -m scripts.generate_state_machine_doc")


if __name__ == "__main__":
    unittest.main()
