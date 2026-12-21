# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The worker answers the questions on the development PR.

Every comment on the development PR is feedback. A development task whose
worker answers every item it carries and changes nothing delivers `no_change`
with a response for each item: the worker gate passes it on as `answered`,
the push job posts the answers, and `answer_feedback` returns to
`development.waiting_ci` on the same head, clearing the feedback the task
carried and charging nothing."""

from __future__ import annotations

import copy
import unittest
from pathlib import Path

from pipeline import collect, engine, lifecycle
from scripts import review_response, worker_gate
from tests import test_late_results as late
from tests.helpers import NOW, SHA_A, policy

POLICY = policy()
CID = "example--proj/12"
RELAY = {"kind": "human_relay", "evidence_id": "review-1", "data": {
    "reviews": [], "comments": [{"id": 20, "reviewer": "owner"}],
    "conversation_comments": [{"id": 30, "reviewer": "owner"}]}}
TASK = {"task": "development_repair", "contribution_id": CID, "revision": 4,
        "expected_head": SHA_A, "ref": "riscv64-dev", "allowed_operations": ["append"],
        "allowed_paths": [".github/workflows/*"], "context": {"reason_evidence": [RELAY]}}
ANSWERS = [{"comment_id": 20, "summary": "`pipx` is not on the riscv64 runner image."},
           {"comment_id": 30, "summary": "The job builds the wheel the release publishes."}]


def proposal(**over):
    value = {"schema_version": 1, "contribution_id": CID, "outcome": "no_change",
             "expected_revision": 4, "expected_head": SHA_A, "ref": "riscv64-dev",
             "operation": "none", "progress": "none", "reconstruction_base": None,
             "diagnosis": "Both comments ask a question; nothing changes.",
             "feedback_responses": copy.deepcopy(ANSWERS)}
    value.update(over)
    return value


class TestTheGate(unittest.TestCase):
    def validate(self, value, task=TASK):
        return worker_gate.validate(task, value, Path("/nonexistent/patches.mbox"))

    def test_answers_to_every_item_are_their_own_verdict(self):
        verdict = self.validate(proposal())
        self.assertEqual(verdict["status"], "answered")
        self.assertEqual(verdict["answered"], [20, 30])
        self.assertIsNone(verdict["failure_class"])

    def test_an_item_without_an_answer_is_no_answer(self):
        # Without a response for every item it is an ordinary `no_change`,
        # which needs a reproduction and is not answered.
        with self.assertRaises(worker_gate.WorkerGateError):
            self.validate(proposal(feedback_responses=ANSWERS[:1]))

    def test_an_answer_changes_nothing(self):
        for over in ({"operation": "append"}, {"changed_files": ["a"]},
                     {"patch_digest": "a" * 64}):
            with self.subTest(over=over), self.assertRaises(worker_gate.WorkerGateError):
                self.validate(proposal(**over))

    def test_only_a_development_task_with_feedback_answers(self):
        self.assertFalse(worker_gate.answers_only(dict(TASK, task="upstream_revision"), proposal()))
        self.assertFalse(worker_gate.answers_only(dict(TASK, context={"reason_evidence": []}),
                                                  proposal(feedback_responses=[])))
        self.assertFalse(worker_gate.answers_only(TASK, proposal(outcome="patch")))


def running():
    rec = late.running("development")
    rec["pending_feedback_evidence_ids"] = ["review-1", "review-9"]
    rec["active_task"] = dict(rec["active_task"], feedback_evidence_ids=["review-1"])
    return rec


def answered(rec):
    return {**late.publication(rec, "no_change"), "status": "answered", "failure_class": None,
            "reason": "answered", "stage": "worker_gate", "answered": [20, 30]}


class TestTheRow(unittest.TestCase):
    def test_answers_return_to_ci_on_the_same_head_and_charge_nothing(self):
        rec = running()
        out = late.tick(rec, [answered(rec)], slots=False)
        self.assertEqual(out.failures, [])
        after = late.final(out, rec)
        kinds = [e["kind"] for e in late.events(out)]
        self.assertEqual(kinds[0], "answer_feedback")
        event = late.events(out)[0]
        self.assertEqual(event["details"]["answered"], [20, 30])
        self.assertFalse(event["revision_bumped"])
        self.assertEqual(engine.state_key(after), "development.waiting_ci")
        self.assertIsNone(after["active_task"])
        self.assertEqual(after["fork"]["head_sha"], rec["fork"]["head_sha"])
        self.assertEqual(after["last_ci_evidence_id"], rec["last_ci_evidence_id"])
        self.assertEqual(after["budget"]["failed_tasks"], rec["budget"]["failed_tasks"])
        # Exactly the feedback the task carried is answered.
        self.assertEqual(after["pending_feedback_evidence_ids"], ["review-9"])

    def test_the_row_charges_nothing_and_keeps_the_head(self):
        edge = lifecycle.find_edge("development.agent_running", "answer_feedback")
        self.assertEqual(edge.target, "development.waiting_ci")
        self.assertEqual(edge.transition.charges, ())
        self.assertEqual(edge.transition.effects.revision, "keep")
        self.assertIn(lifecycle.CARRIED_FEEDBACK, edge.transition.effects.clears)


class FakeApi:
    def __init__(self):
        self.calls = []

    def call(self, method, path, data=None, attempts=5):
        self.calls.append((method, path, data))
        return [] if method == "GET" else {}

    def graphql(self, query, variables):
        self.calls.append(("GRAPHQL", query, variables))
        return {}


class TestThePost(unittest.TestCase):
    def test_answers_are_posted_on_the_task_head_and_threads_stay_open(self):
        api = FakeApi()
        record = {"phase": "development", "fork": {"name": "riseproject-upstreaming/proj",
                                                   "pr_number": 1}}
        actions = review_response.apply(api, record=record, task=TASK, proposal=proposal(),
                                        outcome={"status": "answered", "answered": [20, 30]})
        self.assertEqual(actions, [{"comment_id": 20, "action": "replied"},
                                   {"comment_id": 30, "action": "replied"}])
        reply = next(c for c in api.calls if "/comments/20/replies" in c[1])
        self.assertIn(review_response.marker(20, SHA_A), reply[2]["body"])
        self.assertFalse(any(c[0] == "GRAPHQL" for c in api.calls))


class TestEveryCommentIsFeedback(unittest.TestCase):
    def test_a_question_on_the_development_pr_is_feedback(self):
        class Api:
            def paginate_all(self, path, **kwargs):
                if kwargs.get("report") is not None:
                    kwargs["report"]["pages"] = 1
                return self.paginate(path)

            def paginate(self, path, **kw):
                if "/issues/" in path:
                    return [{"id": 32, "body": "Why not use `pipx install cibuildwheel`?",
                             "created_at": NOW, "user": {"id": 1, "login": "owner"}}]
                return []

            def get(self, path):
                return {"commit": {"committer": {"date": "2020-01-01T00:00:00Z"}}}

        rec = late.running("development")
        rec.update(phase="development", activity="waiting_ci")
        rec["fork"] = dict(rec["fork"], head_sha=SHA_A, pr_number=1)
        result = collect.development_review_feedback(Api(), rec, [1])
        self.assertEqual(result["conversation_comment_ids"], [32])
        self.assertEqual(result["inquiry_conversation_comment_ids"], [])


class TestCommentOfAReviewOnTheHead(unittest.TestCase):
    """A review comment written from the view of one commit of the
    development PR names that commit; the review that submits it names the
    head, and binds it to the head."""

    def feedback(self, review_commit, head_at="2026-11-20T09:00:00Z"):
        class Api:
            def paginate_all(self, path, **kwargs):
                if kwargs.get("report") is not None:
                    kwargs["report"]["pages"] = 1
                return self.paginate(path)

            def paginate(self, path, **kw):
                if path.endswith("/reviews?per_page=100"):
                    return [{"id": 7, "commit_id": review_commit, "state": "CHANGES_REQUESTED",
                             "body": "", "user": {"id": 1, "login": "owner"}}]
                if "/pulls/1/comments" in path:
                    return [{"id": 41, "commit_id": "b" * 40, "pull_request_review_id": 7,
                             "body": "Why can't we use the same steps on `riscv64`?",
                             "path": ".github/workflows/ci_test.yml", "line": 200,
                             "created_at": "2026-11-20T08:00:00Z",
                             "user": {"id": 1, "login": "owner"}}]
                return []

            def get(self, path):
                # By default the head was committed after the comment was
                # written.
                assert path.endswith(f"/commits/{SHA_A}"), path
                return {"commit": {"committer": {"date": head_at}}}

        rec = late.running("development")
        rec.update(phase="handoff", activity="awaiting_submission")
        rec["fork"] = dict(rec["fork"], head_sha=SHA_A, pr_number=1)
        return collect.development_review_feedback(Api(), rec, [1])

    def test_a_comment_on_an_earlier_commit_of_a_review_on_the_head_is_feedback(self):
        result = self.feedback(SHA_A)
        self.assertEqual(result["comment_ids"], [41])
        self.assertEqual(result["comments"][0]["commit_id"], "b" * 40)
        self.assertEqual(result["review_ids"], [])

    def test_a_comment_of_a_review_on_an_earlier_head_is_not(self):
        self.assertIsNone(self.feedback("c" * 40))

    def test_a_comment_from_the_view_of_an_earlier_commit_after_the_head_is_feedback(self):
        # Written from the view of a commit of the series below a debug head:
        # the comment and its review both name that commit, and only the time
        # says it was written on the candidate head.
        result = self.feedback("b" * 40, head_at="2026-11-20T07:00:00Z")
        self.assertEqual(result["comment_ids"], [41])
        self.assertEqual(result["comments"][0]["commit_id"], "b" * 40)


if __name__ == "__main__":
    unittest.main()
