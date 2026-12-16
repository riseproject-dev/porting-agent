# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The live closeio--ciso8601/1 record at the submission gate.

The fixture ``tests/fixtures/live-gate-dev/contribution.json`` is the record
the controller committed, in the current shape of the record:
`handoff.awaiting_submission`, revision 6, development on `riscv64-dev` at
b29a8f4 with development PR #2, pending action ``submit_upstream``. Ticks
keep it, only table verbs move it, and it never loses the fork, the
development PR, the head, or the evidence.
"""

import json
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

import collect
import controller
import engine
import lifecycle
import observe_ci
import reconcile
from tests import helpers
from tests.helpers import OWNER, policy

FIXTURES = Path(__file__).parent / "fixtures" / "live-handoff-r6"
LIVE = Path(__file__).parent / "fixtures" / "live-gate-dev" / "contribution.json"
CID = "closeio--ciso8601/1"
HEAD = "b29a8f49374004d650cf312e9c31848953e5ae60"
FORK = {"head_ref": "riscv64-dev", "head_sha": HEAD, "name": "riseproject-upstreaming/ciso8601",
        "pr_number": 2, "repository_id": 1467208233}
CI_EVIDENCE = "ci-1467208233-45008094068-1"
NOW = "2026-11-23T09:00:00+00:00"
T = datetime.fromisoformat(NOW)
SUBMIT = f"/upstreaming submit-upstream revision=6 head={HEAD}"


def load(name):
    return json.loads((FIXTURES / name).read_text())


def gate_record():
    """The live record at the submission gate, last written at ``NOW``."""
    return dict(json.loads(LIVE.read_text()), updated_at=NOW)


def comment(body, cid=900):
    return {"issue_number": 1, "comment": {"id": cid, "body": body, "user": dict(OWNER)}}


class TestFixture(unittest.TestCase):
    def test_the_fixture_is_the_record_at_the_gate(self):
        record = gate_record()
        self.assertEqual((engine.state_key(record), record["revision"], record["fork"],
                          record["last_ci_evidence_id"], record["pending_human_action"]["kind"]),
                         ("handoff.awaiting_submission", 6, FORK, CI_EVIDENCE, "submit_upstream"))
        self.assertIsNone(engine.state_problem(record))
        evidence = load("evidence-ci.json")
        self.assertEqual((evidence["evidence_id"], evidence["ci"]["head_sha"]), (CI_EVIDENCE, HEAD))


class TestGateRecordUnderTheOrdinaryController(unittest.TestCase):
    """Ticks keep the record; only table verbs move it."""

    def tick(self, record, *, comments=(), publications=(), snapshot=None, head=HEAD, feedback=None,
             slots=True):
        contributions = {"c": record}
        with mock.patch("observe_ci.collect.branch_head", return_value={"head": head}), \
             mock.patch("observe_ci.collect.development_review_feedback", return_value=feedback), \
             mock.patch("observe_ci.collect.ci_snapshot", return_value=snapshot or self.passed()):
            return reconcile.tick(
                helpers.NoReadApi(), reconcile.Snapshot(contributions, {}, {},
                                             {CI_EVIDENCE: load("evidence-ci.json")}),
                policy=policy() if slots else helpers.without_slots(policy()), now=T,
                publications=list(publications), comments=list(comments), task_runs=[])

    def passed(self, head=HEAD, conclusion="success", status="completed"):
        run = {"id": 45008094068, "head_sha": head, "run_attempt": 1, "status": status,
               "conclusion": conclusion if status == "completed" else None, "workflow_id": 426522359,
               "event": "pull_request", "path": ".github/workflows/lint.yml"}
        jobs = [{"id": 1, "run_id": run["id"], "name": "Build - ubuntu-24.04-riscv (riscv64)",
                 "status": status, "conclusion": run["conclusion"], "started_at": "x",
                 "labels": ["ubuntu-24.04-riscv"]}]
        return collect.CiSnapshot(repository={"id": FORK["repository_id"], "full_name": FORK["name"]},
                                  head_sha=head, runs=[run], jobs_by_run={run["id"]: jobs},
                                  artifacts_by_run={})

    def final(self, output, record):
        records = [r for kind, r in output.staged if kind == "contributions"]
        return records[-1] if records else record

    def events(self, output):
        return [e["kind"] for kind, e in output.staged if kind == "events"]

    def test_repeated_ticks_request_no_task_and_change_nothing(self):
        record = gate_record()
        for snapshot in (self.passed(), self.passed(status="in_progress")):
            with self.subTest(status=snapshot.runs[0]["status"]):
                output = self.tick(record, snapshot=snapshot)
                after = self.final(output, record)
                self.assertEqual({k: v for k, v in after.items() if k != "updated_at"},
                                 {k: v for k, v in record.items() if k != "updated_at"})
                self.assertEqual(self.events(output), [])
                self.assertEqual(output.report["requested_effects"], [])
                self.assertEqual(output.report["task_launches"], [])
                self.assertEqual(output.report["controller"]["selected"], [])
                for key in ("provisioning", "effects"):
                    self.assertEqual(output.report[key], [], key)

    def test_no_task_is_ever_selected_for_the_gate(self):
        for record in (gate_record(), dict(gate_record(), paused=True, paused_at=NOW, paused_by="human")):
            result = controller.tick(
                contributions={"c": record}, consumed={}, projects={},
                policy=policy(), inputs=controller.Inputs(now=T))
            self.assertEqual(result.requested_effects, [])
            self.assertEqual(result.staged, [])
            self.assertIsNone(controller._actionable(record))

    def test_submit_upstream_is_accepted_by_the_table(self):
        record = gate_record()
        output = self.tick(record, comments=[comment(SUBMIT)])
        receipt = next(r for kind, r in output.staged if kind == "commands")
        self.assertEqual((receipt["verb"], receipt["result"], receipt["revision"]),
                         ("submit-upstream", "accepted", 6))
        after = self.final(output, record)
        # The rewrite task is allocated in the same tick; nothing is written to
        # the fork and no effect of the handoff is made yet.
        self.assertEqual((engine.state_key(after), lifecycle.submission_step(after)),
                         ("handoff.preparing", lifecycle.STEP_REWRITE))
        self.assertIsNotNone(after["active_task"])
        self.assertEqual(self.events(output), ["submit_upstream", "request_submission_rewrite"])
        self.assertEqual((after["revision"], after["fork"], after["last_ci_evidence_id"]),
                         (6, FORK, CI_EVIDENCE))
        self.assertEqual(after["handoff_approval"]["head"], HEAD)
        self.assertIsNone(after["pending_human_action"])
        self.assertNotIn("active_operation_id", after)
        [work] = output.report["requested_effects"]
        self.assertEqual((work["task"], work["expected_head"]),
                         ("submission_rewrite", HEAD))
        self.assertEqual(output.report["effects"], [])
        wrong = (
            (f"/upstreaming submit-upstream revision=5 head={HEAD}", "stale revision 5, current is 6"),
            (f"/upstreaming submit-upstream revision=6 head={'c' * 40}",
             "head is not the candidate head"),
        )
        for body, reason in wrong:
            with self.subTest(body=body):
                output = self.tick(record, comments=[comment(body)])
                receipt = next(r for kind, r in output.staged if kind == "commands")
                self.assertEqual((receipt["result"], receipt["reason"]), ("rejected", reason))
                self.assertEqual(self.final(output, record), record)
                self.assertEqual(output.report["effects"], [])

    def test_abandon_ends_the_gate_in_one_command(self):
        # The upstream merged the support another way: the change is no longer
        # needed, and one command ends the contribution at the gate.
        record = gate_record()
        body = '/upstreaming abandon revision=6 reason="upstream merged a different enablement"'
        output = self.tick(record, comments=[comment(body)])
        receipt = next(r for kind, r in output.staged if kind == "commands")
        self.assertEqual((receipt["verb"], receipt["result"]), ("abandon", "accepted"))
        after = self.final(output, record)
        self.assertEqual(engine.state_key(after), "closed.idle")
        self.assertEqual((after["terminal_reason"], after["revision"]), ("abandoned", 6))
        self.assertIsNone(after["active_task"])
        # The fork, the development PR, and the evidence are left as they are.
        self.assertEqual((after["fork"], after["last_ci_evidence_id"]), (FORK, CI_EVIDENCE))
        events = [e for kind, e in output.staged if kind == "events"]
        self.assertEqual([e["kind"] for e in events], ["abandon"])
        self.assertEqual(events[0]["details"]["reason"], "upstream merged a different enablement")
        self.assertIsNone(engine.state_problem(after))

    def test_retired_and_inapplicable_commands_are_rejected_and_change_nothing(self):
        record = gate_record()
        cases = (
            (f"/upstreaming approve-handoff revision=6 head={HEAD}", "`approve-handoff` is retired"),
            (f"/upstreaming request-handoff revision=6 head={HEAD}", "`request-handoff` is retired"),
            ("/upstreaming register-upstream-pr revision=6 url=https://github.com/closeio/ciso8601/pull/9",
             "`register-upstream-pr` is retired"),
            ('/upstreaming restart revision=6 reason="x"', "`restart` is retired"),
            ('/upstreaming block revision=6 reason="x"', "`block` is retired"),
            ('/upstreaming resume revision=6 reason="x"', "not paused"),
            (f"/upstreaming retract-pr revision=6 head={HEAD}",
             "`/upstreaming retract-pr` does not apply in `handoff.awaiting_submission`; it "
             "applies in `handoff.waiting_upstream_pr`"),
            (f'/upstreaming refresh revision=6 head={HEAD} reason="x"',
             "`head` does not apply to `/upstreaming refresh` in `handoff.awaiting_submission`"),
            ("/upstreaming resume revision=6 class=optimized_backend reason=x",
             "`class` and `paths` are given on `/upstreaming refresh` in `parked.idle`"),
            ('/upstreaming force-develop revision=6 class=configuration_integration paths=a '
             'reason="x"', "`force-develop` is retired."),
        )
        for body, reason in cases:
            with self.subTest(body=body):
                output = self.tick(record, comments=[comment(body)])
                receipt = next(r for kind, r in output.staged if kind == "commands")
                self.assertEqual(receipt["result"], "rejected")
                self.assertIn(reason, receipt["reason"])
                if "`restart`" in reason:
                    self.assertIn('/upstreaming refresh revision=N [reason="..."]', receipt["reason"])
                elif "`force-develop`" in reason:
                    self.assertIn("/upstreaming refresh revision=N class=", receipt["reason"])
                elif "retired" in reason and "block" not in reason:
                    self.assertIn("/upstreaming submit-upstream revision=N head=FULL_SHA",
                                  receipt["reason"])
                elif "retired" in reason:
                    self.assertIn('/upstreaming pause revision=N [reason="..."]', receipt["reason"])
                self.assertEqual(self.final(output, record), record)
                self.assertEqual(self.events(output), [])

    def test_pause_and_resume_keep_the_submission(self):
        record = gate_record()
        output = self.tick(record, comments=[comment('/upstreaming pause reason="travel"')])
        paused = self.final(output, record)
        self.assertEqual(self.events(output), ["pause"])
        self.assertEqual((engine.state_key(paused), paused["paused"], paused["paused_by"],
                          paused["paused_reason"], paused["revision"]),
                         ("handoff.awaiting_submission", True, "human", "travel", 6))
        held = self.tick(paused, comments=[comment(SUBMIT, cid=901)])
        receipt = next(r for kind, r in held.staged if kind == "commands")
        self.assertEqual((receipt["result"], receipt["reason"]), ("rejected", "contribution is paused"))
        output = self.tick(paused, comments=[comment('/upstreaming resume revision=6 reason="back"', cid=902)])
        resumed = self.final(output, paused)
        self.assertEqual(self.events(output), ["resume_pause"])
        self.assertEqual((engine.state_key(resumed), resumed["paused"], resumed["revision"]),
                         ("handoff.awaiting_submission", False, 7))
        for name in ("fork", "handoff_request", "last_ci_evidence_id", "plan_evidence_id",
                     "pending_human_action", "budget"):
            self.assertEqual(resumed[name], record[name], name)

    def test_park_and_refresh_follow_the_table(self):
        record = gate_record()
        output = self.tick(record, comments=[comment('/upstreaming park revision=6 reason="stop"')])
        parked = self.final(output, record)
        self.assertEqual(self.events(output), ["park_contribution"])
        self.assertEqual((engine.state_key(parked), parked["parked_reason"], parked["previous_phase"]),
                         ("parked.idle", "stop", "handoff"))
        self.assertEqual((parked["fork"], parked["last_ci_evidence_id"]), (FORK, CI_EVIDENCE))
        output = self.tick(record, comments=[comment('/upstreaming refresh revision=6 reason="new base"')])
        refreshed = next(r for kind, r in output.staged
                         if kind == "contributions" and r["refresh"])
        self.assertIn("refresh_planning", self.events(output))
        self.assertEqual(refreshed["refresh"],
                         {"command_id": "comment-900", "reason": "new base", "from_phase": "handoff",
                          "head_sha": HEAD, "pr_number": 2})
        self.assertEqual((refreshed["revision"], refreshed["fork"]), (7, FORK))
        self.assertIsNone(refreshed["handoff_request"])

    def test_a_new_head_returns_to_development_ci_with_the_fork_kept(self):
        record = gate_record()
        new_head = "c" * 40
        output = self.tick(record, head=new_head, snapshot=self.passed(new_head, status="in_progress"))
        after = self.final(output, record)
        self.assertEqual(self.events(output), ["record_head_change"])
        self.assertEqual((engine.state_key(after), after["revision"]), ("development.waiting_ci", 7))
        self.assertEqual(after["fork"], dict(FORK, head_sha=new_head))
        self.assertEqual((after["last_ci_evidence_id"], after["handoff_request"],
                          after["pending_human_action"]), (None, None, None))
        self.assertEqual(output.report["requested_effects"], [])

    def test_a_ci_failure_on_the_candidate_head_returns_for_repair(self):
        record = gate_record()
        output = self.tick(record, snapshot=self.passed(conclusion="failure"), slots=False)
        after = self.final(output, record)
        self.assertEqual(self.events(output), ["return_for_repair"])
        self.assertEqual((engine.state_key(after), after["revision"]), ("development.fix_needed", 7))
        self.assertEqual(after["fork"], FORK)
        self.assertEqual((after["handoff_request"], after["pending_human_action"],
                          after["clean_head_sha"]), (None, None, None))
        self.assertEqual(after["plan_evidence_id"], record["plan_evidence_id"])
        # The row records the evidence of the failure, and no feedback.
        self.assertEqual(after["last_ci_evidence_id"], CI_EVIDENCE)
        self.assertEqual(after["pending_feedback_evidence_ids"], [])

    REVIEW = {"review_ids": [77], "comment_ids": [], "conversation_comment_ids": [],
              "reviews": [{"id": 77, "body": "Please drop the tox change."}],
              "comments": [], "conversation_comments": [],
              "inquiry_comment_ids": [], "inquiry_conversation_comment_ids": [],
              "inquiry_comments": [], "inquiry_conversation_comments": []}

    def test_an_actionable_review_on_the_candidate_head_is_recorded_by_its_row(self):
        record = gate_record()
        for snapshot in (self.passed(), self.passed(status="in_progress")):
            with self.subTest(status=snapshot.runs[0]["status"]):
                output = self.tick(record, feedback=self.REVIEW, snapshot=snapshot,
                                   slots=False)
                after = self.final(output, record)
                self.assertEqual(self.events(output), ["record_actionable_review"])
                self.assertEqual(engine.state_key(after), "development.fix_needed")
                # One transition, one revision.
                self.assertEqual(after["revision"], 7)
                self.assertEqual(after["fork"], FORK)
                self.assertEqual(after["processed_review_ids"], [77])
                self.assertEqual(after["pending_feedback_evidence_ids"],
                                 ["review-1467208233-2-77"])
                self.assertEqual((after["handoff_request"], after["pending_human_action"],
                                  after["clean_head_sha"]), (None, None, None))
                # The CI evidence of the candidate head is kept.
                self.assertEqual(after["last_ci_evidence_id"], CI_EVIDENCE)
                self.assertIn("review-1467208233-2-77",
                              [e["evidence_id"] for kind, e in output.staged if kind == "evidence"])
                event = next(e for kind, e in output.staged if kind == "events")
                self.assertEqual((event["revision_bumped"], event["details"]["from_state"],
                                  event["details"]["to_state"]),
                                 (True, "handoff.awaiting_submission", "development.fix_needed"))

    def test_a_ci_failure_and_a_review_in_the_same_observation_take_both_rows(self):
        """The CI failure applies first (`return_for_repair`); the review
        observed with it is then recorded by `record_actionable_review` in
        `development.fix_needed`, so it is not dropped."""
        record = gate_record()
        output = self.tick(record, feedback=self.REVIEW,
                           snapshot=self.passed(conclusion="failure"), slots=False)
        after = self.final(output, record)
        self.assertEqual(self.events(output), ["return_for_repair", "record_actionable_review"])
        self.assertEqual((engine.state_key(after), after["revision"]), ("development.fix_needed", 8))
        self.assertEqual(after["processed_review_ids"], [77])
        self.assertEqual(after["pending_feedback_evidence_ids"], ["review-1467208233-2-77"])
        self.assertEqual(after["last_ci_evidence_id"], CI_EVIDENCE)
        self.assertEqual((after["handoff_request"], after["pending_human_action"],
                          after["clean_head_sha"]), (None, None, None))
        self.assertIn("review-1467208233-2-77",
                      [e["evidence_id"] for kind, e in output.staged if kind == "evidence"])
        failure, review = [e for kind, e in output.staged if kind == "events"]
        self.assertEqual((failure["cause"]["id"], review["cause"]["id"]),
                         (CI_EVIDENCE, "review-1467208233-2-77"))
        self.assertEqual((review["details"]["from_state"], review["details"]["to_state"]),
                         ("development.fix_needed", "development.fix_needed"))
        self.assertTrue(review["revision_bumped"])

    def test_the_repair_after_a_failure_and_a_review_carries_the_review(self):
        record = gate_record()
        output = self.tick(record, feedback=self.REVIEW,
                           snapshot=self.passed(conclusion="failure"))
        after = self.final(output, record)
        self.assertEqual(self.events(output),
                         ["return_for_repair", "record_actionable_review", "request_repair"])
        self.assertEqual(engine.state_key(after), "development.agent_running")
        self.assertIn("review-1467208233-2-77", after["active_task"]["feedback_evidence_ids"])

    def test_an_explanation_a_review_and_a_ci_failure_in_one_observation(self):
        record = gate_record()
        feedback = dict(self.REVIEW, inquiry_conversation_comment_ids=[88],
                        inquiry_conversation_comments=[{"id": 88, "body": "Why riscv64 only?"}])
        output = self.tick(record, feedback=feedback,
                           snapshot=self.passed(conclusion="failure"), slots=False)
        after = self.final(output, record)
        self.assertEqual(self.events(output),
                         ["record_explanation", "return_for_repair", "record_actionable_review"])
        self.assertEqual((engine.state_key(after), after["revision"]), ("development.fix_needed", 8))
        self.assertEqual((after["processed_review_ids"],
                          after["processed_pr_conversation_comment_ids"]), ([77], [88]))
        self.assertEqual(after["last_ci_evidence_id"], CI_EVIDENCE)

    def test_an_explanation_only_comment_keeps_the_gate(self):
        record = gate_record()
        feedback = {"review_ids": [], "comment_ids": [], "conversation_comment_ids": [],
                    "reviews": [], "comments": [], "conversation_comments": [],
                    "inquiry_comment_ids": [], "inquiry_conversation_comment_ids": [88],
                    "inquiry_comments": [],
                    "inquiry_conversation_comments": [{"id": 88, "body": "Why riscv64 only?"}]}
        output = self.tick(record, feedback=feedback)
        after = self.final(output, record)
        self.assertEqual(self.events(output), ["record_explanation"])
        self.assertEqual(engine.state_key(after), "handoff.awaiting_submission")
        self.assertEqual((after["revision"], after["handoff_request"], after["pending_human_action"]),
                         (6, record["handoff_request"], record["pending_human_action"]))
        self.assertEqual((after["fork"], after["last_ci_evidence_id"]), (FORK, CI_EVIDENCE))
        self.assertEqual(after["processed_pr_conversation_comment_ids"], [88])
        self.assertEqual(output.report["requested_effects"], [])
        self.assertEqual(output.report["controller"]["selected"], [])
        event = next(e for kind, e in output.staged if kind == "events")
        self.assertEqual((event["revision_bumped"], event["cause"]["type"]), (False, "observation"))
        self.assertIn("inquiry-1467208233-2-88",
                      [e["evidence_id"] for kind, e in output.staged if kind == "evidence"])
        # The same comment is not recorded twice.
        again = self.tick(after)
        self.assertEqual(self.events(again), [])

    def test_an_explanation_and_a_review_in_one_observation_take_both_rows(self):
        record = gate_record()
        feedback = dict(self.REVIEW, inquiry_conversation_comment_ids=[88],
                        inquiry_conversation_comments=[{"id": 88, "body": "Why riscv64 only?"}])
        output = self.tick(record, feedback=feedback, slots=False)
        after = self.final(output, record)
        self.assertEqual(self.events(output), ["record_explanation", "record_actionable_review"])
        self.assertEqual((engine.state_key(after), after["revision"]), ("development.fix_needed", 7))
        self.assertEqual((after["processed_review_ids"],
                          after["processed_pr_conversation_comment_ids"]), ([77], [88]))

    def test_a_late_worker_result_is_recorded_and_never_folded(self):
        record = gate_record()
        task = {"contribution_id": CID, "revision": 6}
        for status in ("rejected", "no_change", "published"):
            with self.subTest(status=status):
                publication = {"status": status, "task": task, "worker_run_id": "45013412209",
                               "publication_artifact_id": 14760000001, "operation": None,
                               "artifact": None}
                output = self.tick(record, publications=[publication])
                after = self.final(output, record)
                self.assertEqual(self.events(output), ["record_late_effect"])
                self.assertEqual(dict(after, processed_results=[]),
                                 dict(record, processed_results=[]))
                self.assertIn(14760000001, after["processed_results"])
                self.assertEqual(output.report["requested_effects"], [])

    def test_observation_leaves_other_handoff_states_alone(self):
        record = dict(gate_record(), activity="preparing", pending_human_action=None)
        with mock.patch("observe_ci.collect.branch_head", return_value={"head": "c" * 40}):
            observation = observe_ci.observe(object(), contributions={"c": record}, contracts={}, policy=policy(), now=NOW)
        self.assertEqual([kind for kind, _ in observation.staged], [])
        self.assertEqual(observation.report[0]["note"],
                         "handoff.preparing is not observed at the step rewrite")


if __name__ == "__main__":
    unittest.main()
