# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""A worker's question for a human waits for the human.

The outcome `needs_clarification` of a patch, repair or revision task is a
question that only a human can answer. The worker gate passes it on as its own
verdict, the row `require_clarification` takes the Result from
`*.agent_running` to `*.waiting_human` with the pending action
`answer_question` (nothing is charged, the task is cleared), the question is
stored as `worker_question` evidence and posted on the tracking issue, and the
resume requests a new task that carries the answer as steering. The record
migration returns a contribution that the rejections of such a question
exhausted (`example-org/gadget#12` in `tests/fixtures/live-gadget-clarification`)
to the wait for its answer."""

from __future__ import annotations

import copy
import json
import re
import shutil
import tempfile
import unittest
from pathlib import Path

import commands
import engine
import issue_status
import lifecycle
import schemas
import state
import status_ledger
import task_history
import worker_gate
import worker_report
from tests import test_late_results as late
from tests import test_upstream_review_table as review
from tests.helpers import NOW, SHA_A, apply_command, policy

FIXTURE = Path(__file__).parent / "fixtures" / "live-gadget-clarification"
POLICY = policy()
CID = "example-org--gadget/12"
NAME = "example-org--gadget--12"
MIGRATION_AT = "2026-12-01T12:00:00+00:00"
QUESTION = ("the only failing job is not caused by the series, so a human must decide.\n\n"
            "QUESTION FOR A HUMAN: fork CI job `python (ubuntu-latest, 3.9)` fails at "
            "actions/setup-python@v5 because ubuntu-latest has no CPython 3.9 "
            "(https://github.com/actions/runner-images/issues/1). Options:\n"
            "(a) accept this unrelated failure and merge;\n"
            "(b) pin the job to ubuntu-22.04.")
ASKED = dict(status="needs_clarification", failure_class=None, reason=QUESTION,
             stage="worker_gate")


def asked(record, **over):
    return {**late.publication(record, "no_change"), **ASKED, **over}


def running(phase):
    """A record whose task runs: a development task, or a revision task."""
    if phase == "development":
        return late.running("development")
    return review.record("agent_running", pending_feedback_evidence_ids=["review-old"],
                         active_task=dict(review.REVISION_TASK, feedback_evidence_ids=["review-old"]))


def tick(rec, results):
    """One tick that folds ``results`` and requests nothing else."""
    if rec["phase"] == "development":
        return late.tick(rec, results, capacity_ok=False)
    return review.tick(rec, results)


def final(out, rec):
    return late.final(out, rec)


def events(out):
    return late.events(out)


class TestTheRows(unittest.TestCase):
    def fold(self, phase):
        rec = running(phase)
        out = tick(rec, [asked(rec)])
        self.assertEqual(out.failures, [])
        return rec, out, final(out, rec)

    def test_a_question_waits_for_a_human_and_charges_nothing(self):
        for phase in ("development", "upstream_review"):
            with self.subTest(phase=phase):
                rec, out, after = self.fold(phase)
                self.assertEqual([e["kind"] for e in events(out)], ["require_clarification"])
                self.assertEqual(engine.state_key(after), f"{phase}.waiting_human")
                self.assertEqual(after["pending_human_action"]["kind"], "answer_question")
                self.assertIsNone(after["pending_human_action"]["counter"])
                self.assertIsNone(after["active_task"])
                self.assertEqual(after["revision"], rec["revision"])
                self.assertEqual(after["budget"], rec["budget"])
                self.assertFalse(events(out)[0]["revision_bumped"])
                self.assertNotIn("charged", events(out)[0]["details"])
                self.assertIsNone(engine.state_problem(after))

    def test_the_question_is_stored_bounded_and_redacted(self):
        rec = running("development")
        token = "ghp_" + "a" * 36
        out = tick(rec, [asked(rec, reason=f"QUESTION FOR A HUMAN: use {token}? " + "x" * 5000)])
        stored = [r for kind, r in out.staged if kind == "evidence"]
        # The question, and the report of the attempt that asked it.
        self.assertEqual([r["kind"] for r in stored], ["worker_question", "worker_report"])
        self.assertEqual(stored[1]["data"]["question_evidence_id"], stored[0]["evidence_id"])
        self.assertNotIn(token, json.dumps(stored[1]))
        text = stored[0]["summary"]
        self.assertNotIn(token, json.dumps(stored[0]))
        self.assertLessEqual(len(text), worker_report.MAX_QUESTION + 40)
        self.assertIn("[truncated:", text)
        event = events(out)[0]
        self.assertEqual(event["details"]["question_evidence_id"], stored[0]["evidence_id"])
        self.assertEqual(event["details"]["question"], text)

    def test_it_is_neither_a_rejection_nor_a_late_effect_nor_the_old_reasons(self):
        rec = running("development")
        out = tick(rec, [asked(rec)])
        self.assertNotIn("reject_patch_proposal", [e["kind"] for e in events(out)])
        self.assertEqual(final(out, rec)["budget"]["no_progress_streak"],
                         rec["budget"]["no_progress_streak"])
        # A question that arrives after the work was stopped is recorded only.
        stopped = copy.deepcopy(rec)
        stopped["active_task"] = None
        stopped["activity"] = "fix_needed"
        out = tick(stopped, [asked(stopped)])
        self.assertEqual([e["kind"] for e in events(out)], ["record_late_effect"])

    def test_the_table_names_the_rows(self):
        for state_key in ("development.agent_running", "upstream_review.agent_running"):
            row = [e for e in lifecycle.state_edges(state_key) if e.verb == "require_clarification"]
            self.assertEqual(len(row), 1)
            self.assertEqual(row[0].target, state_key.replace("agent_running", "waiting_human"))
            self.assertEqual(row[0].transition.charges, ())
            self.assertIn("pending_human_action=answer_question", row[0].transition.effects.sets)
            self.assertEqual(row[0].transition.effects.task, "clear")


class TestTheGate(unittest.TestCase):
    TASK = {"task": "development_repair", "contribution_id": CID, "revision": 4,
            "expected_head": SHA_A, "ref": "riscv64-dev", "allowed_operations": ["append"],
            "allowed_paths": [".github/workflows/*"]}

    def proposal(self, **over):
        proposal = {"schema_version": 1, "contribution_id": CID, "outcome": "needs_clarification",
                    "expected_revision": 4, "expected_head": SHA_A, "ref": "riscv64-dev",
                    "operation": "none", "progress": "none", "reconstruction_base": SHA_A,
                    "diagnosis": QUESTION}
        proposal.update(over)
        return proposal

    def validate(self, proposal):
        return worker_gate.validate(self.TASK, proposal, Path("/nonexistent/patches.mbox"))

    def test_a_question_is_its_own_verdict(self):
        verdict = self.validate(self.proposal())
        self.assertEqual(verdict["status"], "needs_clarification")
        self.assertIsNone(verdict["failure_class"])
        self.assertEqual(verdict["reason"], QUESTION)
        # No reproduction and no report are required for a question.
        self.assertNotIn("reproduction", self.proposal())

    def test_a_blocked_outcome_is_still_blocked(self):
        for outcome in ("blocked", "park_recommended"):
            with self.subTest(outcome=outcome), self.assertRaises(worker_gate.WorkerGateError):
                self.validate(self.proposal(outcome=outcome))

    def test_a_question_carries_no_patch_and_asks_something(self):
        for over in ({"diagnosis": "  "}, {"operation": "append"}, {"changed_files": ["a"]},
                     {"patch_digest": "a" * 64}):
            with self.subTest(over=over), self.assertRaises(worker_gate.WorkerGateError):
                self.validate(self.proposal(**over))

    def test_the_question_is_bounded(self):
        verdict = self.validate(self.proposal(diagnosis="q" * 9000))
        self.assertEqual(len(verdict["reason"]), worker_gate.MAX_QUESTION)

    def test_the_workflow_passes_the_verdict_on_without_a_rejection(self):
        text = (Path(__file__).parents[1] / ".github/workflows/worker.md").read_text()
        branch = text.index('"$gate_status" = needs_clarification')
        step = text[branch:text.index("else", branch)]
        self.assertIn('status:"needs_clarification"', step)
        self.assertNotIn("rejected", step)


class TestTheEntry(unittest.TestCase):
    def entry(self, phase="development"):
        rec = running(phase)
        out = tick(rec, [asked(rec)])
        record, event = final(out, rec), events(out)[0]
        event = dict(event, sequence=7)
        return record, event, status_ledger.render(event, record, "https://example.invalid/run/1")

    def test_the_entry_names_the_decision_and_the_command(self):
        for phase in ("development", "upstream_review"):
            with self.subTest(phase=phase):
                record, event, text = self.entry(phase)
                visible = text.split("<details>")[0]
                self.assertTrue(visible.startswith(
                    "The agent needs a decision before it can continue."), visible)
                self.assertIn("**Your action:** Answer in a comment on this issue, then post "
                              f'`/upstreaming resume revision={record["revision"]} reason="..."`',
                              visible)
                bullets = [line for line in visible.splitlines() if line.startswith("- ")]
                self.assertEqual(len(bullets), 2, visible)
                # Only development can make the plan again for an answer.
                self.assertEqual(phase == "development",
                                 f'`/upstreaming refresh revision={record["revision"]} reason="..."` '
                                 "instead." in visible, visible)
                self.assertTrue(bullets[0].startswith("- **Question:** fork CI job"), bullets[0])
                self.assertEqual(bullets[1], "- **Options:**", bullets[1])
                options = [line for line in visible.splitlines() if line.startswith("  - ")]
                self.assertTrue(options[0].startswith("  - (a) accept"), options)
                self.assertTrue(options[1].startswith("  - (b) pin the job"), options)

    def test_no_url_is_bare(self):
        _record, _event, text = self.entry()
        visible = text.split("<details>")[0]
        self.assertNotRegex(visible, r"https?://")
        self.assertIn("link", visible)
        # Every link of the technical part is a Markdown link.
        for match in re.finditer(r"https?://\S+", text):
            self.assertEqual(text[match.start() - 2:match.start()], "](", match.group(0))

    def test_the_question_cannot_render(self):
        rec = running("development")
        evil = "QUESTION FOR A HUMAN: <!-- x --> `code` <script>alert(1)</script> Options: (a) y"
        out = tick(rec, [asked(rec, reason=evil)])
        text = status_ledger.render(dict(events(out)[0], sequence=7), final(out, rec),
                                    "https://example.invalid/run/1")
        visible = text.split("<details>")[0]
        self.assertNotIn("<!--", visible)
        self.assertNotIn("<script>", visible)
        self.assertIn("\\<script\\>", visible)
        self.assertNotIn("`code`", visible)
        self.assertIn("- **Question:** ", visible)

    def test_mentions_and_references_notify_nothing(self):
        rec = running("development")
        text = "QUESTION FOR A HUMAN: ask @someone about #12 and a/b#3, mail x@y.z? *x* (a) one (e) two (b) three"
        out = tick(rec, [asked(rec, reason=text)])
        visible = status_ledger.render(dict(events(out)[0], sequence=7), final(out, rec),
                                       "https://example.invalid/run/1").split("<details>")[0]
        self.assertIn("`@someone`", visible)
        self.assertIn("`#12`", visible)
        self.assertIn("`a/b#3`", visible)
        self.assertIn("x@y.z", visible)
        self.assertNotIn("`@y", visible)
        self.assertIn("\\*x\\*", visible)
        self.assertIn("  - (a) one (e) two\n  - (b) three", visible)


class TestResume(unittest.TestCase):
    def test_a_resume_requests_a_new_task_that_keeps_the_feedback(self):
        rec = running("development")
        rec["pending_feedback_evidence_ids"] = ["review-1"]
        waiting = final(tick(rec, [asked(rec)]), rec)
        body = commands.parse(f'/upstreaming resume revision={waiting["revision"]} reason="(a)"')
        out = apply_command(waiting, body)
        self.assertTrue(out.accepted, out.reason)
        self.assertEqual(engine.state_key(out.record), "development.fix_needed")
        self.assertIsNone(out.record["pending_human_action"])
        self.assertEqual(out.record["pending_feedback_evidence_ids"], ["review-1"])
        self.assertEqual(out.record["revision"], waiting["revision"] + 1)
        # No no_progress was spent while the human was asked.
        self.assertEqual(out.record["budget"]["no_progress_streak"],
                         rec["budget"]["no_progress_streak"])

    def test_a_resume_in_upstream_review_requests_a_revision(self):
        rec = running("upstream_review")
        waiting = final(tick(rec, [asked(rec)]), rec)
        body = commands.parse(f'/upstreaming resume revision={waiting["revision"]} reason="(b)"')
        out = apply_command(waiting, body)
        self.assertTrue(out.accepted, out.reason)
        self.assertEqual(engine.state_key(out.record), "upstream_review.fix_needed")
        self.assertIsNone(out.record["pending_human_action"])

    def test_the_next_task_reads_the_question_beside_the_answer(self):
        rec = running("development")
        out = tick(rec, [asked(rec)])
        question = [r for kind, r in out.staged if kind == "evidence"][0]
        answer = {"evidence_id": "steer-1", "kind": "human_steering",
                  "contribution_id": rec["contribution_id"], "collected_at": NOW,
                  "schema_version": 1, "policy_version": "t", "summary": "x"}
        _steer, timeline, _omitted, sources, _plans = task_history._entries(
            rec, {question["evidence_id"]: question, "steer-1": answer})
        entries = [e for e in timeline if e["kind"] == "worker_question"]
        self.assertEqual(len(entries), 1)
        self.assertIn("QUESTION FOR A HUMAN", entries[0]["question"])
        self.assertIn(question["evidence_id"], sources)


class TestTheIssue(unittest.TestCase):
    def test_a_wait_keeps_the_status_but_reopens_a_closed_issue(self):
        parked_status = {"category": "not_planned", "name": "Not planned"}
        waiting = running("development")
        waiting.update(activity="waiting_human", active_task=None,
                       pending_human_action={"kind": "answer_question", "requested_at": NOW,
                                             "reminded_at": None, "escalated_at": None,
                                             "counter": None})
        self.assertEqual(issue_status.desired(waiting), (None, frozenset()))
        self.assertEqual(issue_status.reopening(waiting, parked_status), issue_status.IN_PROGRESS)
        for status in ({"category": "started", "name": "In review"},
                       {"category": "planned", "name": "Todo"}, None):
            self.assertIsNone(issue_status.reopening(waiting, status))
        self.assertIsNone(issue_status.reopening(dict(waiting, paused=True), parked_status))
        review = dict(waiting, phase="upstream_review")
        self.assertEqual(issue_status.reopening(review, parked_status), issue_status.IN_REVIEW)
        for phase in ("parked", "closed", "release_wait", "released"):
            self.assertIsNone(issue_status.reopening(dict(waiting, phase=phase), parked_status))

    def test_leaving_parked_removes_the_label_and_reopens_the_issue(self):
        # The committed record, with the fields of today's record schema.
        record = state.migrated_view("contributions",
                                     json.loads((FIXTURE / "record.json").read_text()))
        self.assertEqual(issue_status.desired(record)[1], frozenset({issue_status.PARKED_LABEL}))
        migrated = self.migrated(record)
        self.assertEqual(issue_status.desired(migrated), (None, frozenset()))
        issue = {"number": 12, "labels": [{"name": "upstreaming-request"},
                                          {"name": issue_status.PARKED_LABEL}],
                 "state": "closed", "status": {"category": "not_planned", "name": "Not planned"}}
        api = _Api({12: issue})
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / ".state/contributions"
            path.mkdir(parents=True)
            (path / f"{NAME}.json").write_text(json.dumps(migrated))
            receipts = issue_status.project(root, api, emit=lambda _line: None)
        self.assertEqual(receipts[0]["result"], "status_set")
        self.assertEqual(receipts[0]["labels_removed"], [issue_status.PARKED_LABEL])
        self.assertEqual(api.deleted, [issue_status.PARKED_LABEL])
        self.assertEqual(api.patched, [{"status": issue_status.IN_PROGRESS}])

    @staticmethod
    def migrated(record):
        events_ = [json.loads(p.read_text()) for p in sorted((FIXTURE / "events").glob("*.json"))]
        done = state.migrate_clarification_recovery(record, events_, policy=POLICY, now=MIGRATION_AT)
        return done[0]


class _Api:
    """The status API of the control repository, for one closed issue."""

    def __init__(self, issues):
        self.issues = issues
        self.deleted, self.patched = [], []

    def request(self, method, path, body=None):
        number = int(re.search(r"/issues/(\d+)", path).group(1)) if "/issues/" in path else None
        if path.endswith("planning-statuses"):
            return [{"name": n} for n in ("Todo", "In progress", "In review", "Done", "Not planned")]
        if method == "GET" and "labels=" in path:
            return list(self.issues.values())
        if method == "DELETE":
            self.deleted.append(path.rsplit("/", 1)[-1])
            return None
        if method == "PATCH":
            self.patched.append(body)
            names = {"In progress": "started", "In review": "started"}
            return dict(self.issues[number], state="open",
                        status={"category": names.get(body["status"], "planned"),
                                "name": body["status"]})
        raise AssertionError((method, path))


class TestTheMigration(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.events = self.root / f".state/events/{NAME}"
        shutil.copytree(FIXTURE / "events", self.events)
        # The committed record of the fixture is older than today's record
        # schema: the field migration (``state.migrate_record_fields``) runs
        # before this one, so the tests start from its result.
        self.committed = json.loads((FIXTURE / "record.json").read_text())
        self.record = state.migrated_view("contributions", self.committed)
        self.write(self.record)

    def write(self, record):
        path = self.root / f".state/contributions/{NAME}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record, indent=2, sort_keys=True))

    def read(self):
        return json.loads((self.root / f".state/contributions/{NAME}.json").read_text())

    def apply(self, now=MIGRATION_AT):
        return state.apply_pending_record_migrations(self.root, POLICY, now=now)

    def recovered(self):
        return [e for e in state.contribution_events(self.root, CID)
                if e["kind"] == state.CLARIFICATION_MIGRATED]

    def test_the_fixture_is_the_parked_record(self):
        self.assertEqual((self.record["phase"], self.record["previous_phase"]),
                         ("parked", "development"))
        self.assertEqual(self.record["budget"]["no_progress_streak"], 2)
        reasons = {e["sequence"]: (e["details"] or {}).get("reason", "")[:27]
                   for e in state.contribution_events(self.root, CID)
                   if e["kind"] == "reject_patch_proposal"}
        self.assertEqual(reasons[18], "Outcome needs_clarification")
        self.assertEqual([n for n in reasons if n != 18], [20, 26, 28])

    def test_a_parked_record_waits_for_its_answer(self):
        self.assertEqual(state.pending_record_migrations(self.root, POLICY),
                         [f".state/contributions/{NAME}.json"])
        written = self.apply()
        self.assertIn(f".state/contributions/{NAME}.json", written)
        after = self.read()
        self.assertEqual(engine.state_key(after), "development.waiting_human")
        self.assertEqual(after["pending_human_action"],
                         {"kind": "answer_question", "requested_at": MIGRATION_AT,
                          "reminded_at": None, "escalated_at": None, "counter": None})
        self.assertEqual((after["budget"]["no_progress_streak"],
                          after["parked_reason"], after["previous_phase"]),
                         (0, None, None))
        # Only the wait and the budgets changed: the revision,
        # the head, the plan and the history of work are the record's.
        keep = ("revision", "fork", "plan_evidence_id", "scope_paths", "generation",
                "processed_results", "pending_feedback_evidence_ids", "active_task")
        self.assertEqual({k: after[k] for k in keep}, {k: self.record[k] for k in keep})
        self.assertEqual(after["budget"]["attempts_used"], self.record["budget"]["attempts_used"])
        self.assertIsNone(engine.state_problem(after))
        schemas.validate("contribution", after)

    def test_the_committed_record_is_migrated_in_full(self):
        """The record as it was committed takes the field migration and this
        one in the same pass, and ends where the migrated record does."""
        self.assertTrue(state.needs_field_migration(self.committed))
        self.write(self.committed)
        self.assertEqual(state.pending_record_migrations(self.root, POLICY),
                         [f".state/contributions/{NAME}.json"])
        self.apply()
        after = self.read()
        self.assertEqual(engine.state_key(after), "development.waiting_human")
        self.assertEqual(after["pending_human_action"]["kind"], "answer_question")
        schemas.validate("contribution", after)
        self.assertEqual([e["kind"] for e in state.contribution_events(self.root, CID)][-2:],
                         [state.FIELD_MIGRATED, state.CLARIFICATION_MIGRATED])
        self.assertEqual(state.pending_record_migrations(self.root, POLICY), [])

    def test_a_record_waiting_for_an_exhausted_repair_budget_waits_for_its_answer(self):
        self.write(dict(self.record, phase="development", activity="waiting_human",
                        parked_reason=None, previous_phase=None,
                        pending_human_action={
                            "kind": "repair_budget_exhausted", "requested_at": MIGRATION_AT,
                            "reminded_at": None, "escalated_at": None,
                            "counter": "no_progress"}))
        self.apply()
        after = self.read()
        self.assertEqual(engine.state_key(after), "development.waiting_human")
        self.assertEqual(after["pending_human_action"]["kind"], "answer_question")
        self.assertEqual(after["budget"]["no_progress_streak"], 0)
        self.assertEqual(len(self.recovered()), 1)

    def test_the_event_and_the_evidence_carry_the_question(self):
        self.apply()
        (event,) = self.recovered()
        self.assertEqual(event["cause"], {"type": "migration", "id": state.CLARIFICATION_MIGRATION})
        self.assertEqual(event["details"]["refunded"], [18, 20, 26, 28])
        self.assertNotIn("refresh_event", event["details"])
        self.assertEqual(event["details"]["returned"], {"no_progress": 2})
        self.assertEqual(event["details"]["returned_to"], "development.waiting_human")
        self.assertIn("QUESTION FOR A HUMAN: fork CI job", event["details"]["question"])
        self.assertFalse(event["details"]["question"].startswith("Outcome"))
        evidence = json.loads((self.root / ".state/evidence" /
                               f"{event['details']['question_evidence_id']}.json").read_text())
        self.assertEqual((evidence["kind"], evidence["summary"]),
                         ("worker_question", event["details"]["question"]))
        schemas.validate("evidence", evidence)

    def test_the_entry_shows_the_question_and_never_a_bare_url(self):
        self.apply()
        (event,) = self.recovered()
        text = status_ledger.render(event, self.read(), "https://example.invalid/run/1")
        visible = text.split("<details>")[0]
        self.assertTrue(visible.startswith("The agent needs a decision before it can continue."))
        self.assertIn("- **Question:** fork CI job", visible)
        self.assertIn("  - (a) accept this unrelated failure", visible)
        self.assertNotRegex(visible, r"https?://")

    def test_it_is_idempotent(self):
        self.apply()
        before = (self.read(), len(state.contribution_events(self.root, CID)))
        self.assertEqual(state.pending_record_migrations(self.root, POLICY), [])
        self.assertEqual(self.apply(now="2026-12-01T13:00:00+00:00"), [])
        self.assertEqual((self.read(), len(state.contribution_events(self.root, CID))), before)

    def test_it_is_bounded_by_its_cutoff(self):
        late = json.loads((self.events / "00000018.json").read_text())
        late["at"] = engine.CLARIFICATION_CUTOFF
        (self.events / "00000018.json").write_text(json.dumps(late))
        self.assertEqual(state.pending_record_migrations(self.root, POLICY), [])
        self.assertEqual(self.read(), self.record)
        created = dict(self.record, created_at=engine.CLARIFICATION_CUTOFF)
        self.write(created)
        (self.events / "00000018.json").write_text(json.dumps(dict(late, at="2026-12-01T01:40:48+00:00")))
        self.assertEqual(state.pending_record_migrations(self.root, POLICY), [])

    def test_a_streak_that_did_not_start_with_the_question_is_not_touched(self):
        other = json.loads((self.events / "00000018.json").read_text())
        other["details"]["reason"] = "reproduction lacks a passing direct command"
        (self.events / "00000018.json").write_text(json.dumps(other))
        self.assertEqual(state.pending_record_migrations(self.root, POLICY), [])

    def test_progress_ends_the_streak(self):
        # A published patch after the question starts the streak again: the
        # later rejections are the worker's own.
        events_ = state.contribution_events(self.root, CID)
        self.assertEqual([e["sequence"] for e in engine.clarification_streak(events_, set())],
                         [18, 20, 26, 28])
        later = [dict(e, kind="record_pushed_patch") if e["sequence"] == 22 else e
                 for e in events_]
        self.assertEqual([e["sequence"] for e in engine.clarification_streak(later, set())],
                         [26, 28])
        self.assertIsNone(engine.refund_clarification(
            self.record, later, set(), policy=POLICY, now=MIGRATION_AT))

    def test_other_records_are_unchanged(self):
        other = copy.deepcopy(self.record)
        other.update(contribution_id="example-org--other/3", project_id="example-org--other",
                     budget=dict(other["budget"], no_progress_streak=1), phase="development",
                     activity="fix_needed", parked_reason=None, previous_phase=None)
        self.assertFalse(state.needs_clarification_recovery(other))
        waiting = copy.deepcopy(self.record)
        waiting.update(phase="development", activity="waiting_human", parked_reason=None,
                       previous_phase=None,
                       pending_human_action={"kind": "answer_question", "requested_at": NOW,
                                             "reminded_at": None, "escalated_at": None,
                                             "counter": None})
        self.assertIsNone(state.migrate_clarification_recovery(
            waiting, state.contribution_events(self.root, CID), policy=POLICY, now=MIGRATION_AT))


if __name__ == "__main__":
    unittest.main()
