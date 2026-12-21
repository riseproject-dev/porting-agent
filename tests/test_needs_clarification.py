# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""A worker's question for a human waits for the human.

The outcome `needs_clarification` of a patch, repair or revision task is a
question that only a human can answer. The worker gate passes it on as its own
verdict, the row `require_clarification` takes the Result from
`*.agent_running` to `*.waiting_human` with the pending action
`answer_question` (nothing is charged, the task is cleared), the question is
stored as `worker_question` evidence and posted on the tracking issue, and the
resume requests a new task that carries the answer as steering.
`tests/fixtures/live-gadget-clarification` is a parked contribution
(`example-org/gadget#12`)."""

from __future__ import annotations

import copy
import json
import re
import tempfile
import unittest
from pathlib import Path

from pipeline import (
    commands,
    engine,
    issue_links,
    issue_status,
    lifecycle,
    status_ledger,
    task_history,
    worker_report,
)
from scripts import worker_gate
from tests import test_late_results as late
from tests import test_upstream_review_table as review
from tests.helpers import NOW, SHA_A, apply_command, policy

FIXTURE = Path(__file__).parent / "fixtures" / "live-gadget-clarification"
POLICY = policy()
CID = "example-org--gadget/12"
NAME = "example-org--gadget--12"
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
        return late.tick(rec, results, slots=False)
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
        self.assertEqual(final(out, rec)["budget"]["failed_tasks"],
                         rec["budget"]["failed_tasks"])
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
                self.assertIn("**Your action:** Answer in a comment on this issue", visible)
                self.assertIn(f'```text\n  /upstreaming resume revision={record["revision"]} '
                              'reason="..."', visible)
                # Both offer the resume that grants files outside the scope;
                # only the upstream PR needs `rewrite` granted.
                self.assertIn(f'/upstreaming resume revision={record["revision"]} paths=FILE,FILE ',
                              visible)
                self.assertEqual(phase == "upstream_review", "operations=rewrite" in visible)
                # Paragraphs, not bullets, so that a quote reply keeps them whole.
                self.assertFalse([line for line in visible.splitlines() if line.startswith("- ")],
                                 visible)
                # Only development can make the plan again for an answer.
                self.assertEqual(phase == "development",
                                 "post this instead:\n\n  ```text\n  /upstreaming refresh "
                                 f'revision={record["revision"]} reason="..."' in visible, visible)
                self.assertIn("\n\n**Question:**\n> fork CI job", visible)
                self.assertIn("\n\n**Options:**\n\n1. accept", visible)
                options = [line for line in visible.splitlines() if re.match(r"\d\. ", line)]
                self.assertTrue(options[0].startswith("1. accept"), options)
                self.assertTrue(options[1].startswith("2. pin the job"), options)

    def test_only_a_github_url_is_shown(self):
        _record, _event, text = self.entry()
        visible = text.split("<details>")[0]
        self.assertIn("[actions/runner-images#1](https://github.com/actions/runner-images/issues/1)",
                      visible)
        for match in re.finditer(r"https?://[^\s)]+", visible):
            self.assertTrue(match.group(0).startswith("https://github.com/"), match.group(0))
            self.assertEqual(visible[match.start() - 2:match.start()], "](", match.group(0))
        rec = running("development")
        out = tick(rec, [asked(rec, reason="QUESTION FOR A HUMAN: see https://evil.example/x "
                                           "and [this](http://evil.example/y)? Options: (a) y")])
        shown = status_ledger.render(dict(events(out)[0], sequence=7), final(out, rec),
                                     "https://example.invalid/run/1").split("<details>")[0]
        self.assertNotIn("evil.example", shown)
        self.assertIn("see link and this?", shown)
        # Every link of the technical part is a Markdown link too.
        details = text.split("<details>", 1)[1]
        for match in re.finditer(r"https?://\S+", details):
            self.assertEqual(details[match.start() - 2:match.start()], "](", match.group(0))

    def test_an_option_named_in_the_question_stays_in_it(self):
        rec = running("development")
        text = ("QUESTION FOR A HUMAN: the resume after option (a) asked again. How to proceed?"
                "\n\nOptions:\n(a) open the PR by hand.\n(b) change the pipeline.")
        out = tick(rec, [asked(rec, reason=text)])
        visible = status_ledger.render(dict(events(out)[0], sequence=7), final(out, rec),
                                       "https://example.invalid/run/1").split("<details>")[0]
        self.assertIn("**Question:**\n> the resume after option (a) asked again. How to proceed?",
                      visible)
        options = [line for line in visible.splitlines() if re.match(r"\d\. ", line)]
        self.assertEqual(options, ["1. open the PR by hand.", "2. change the pipeline."],
                         visible)

    def test_the_question_of_gmpy2_15_renders_as_the_worker_wrote_it(self):
        # The question recorded as question-gmpy2--gmpy2--15-r7-49819845247:
        # it names "option (a)" before its Options label and ends with a
        # Recommendation label. The comment posted for it split the question
        # at that first "(a)", which pushed the whole question into option
        # (a), and folded the recommendation into option (b).
        text = ("QUESTION FOR A HUMAN: `/upstreaming resume revision=5` after selecting option (a) "
                "re-dispatched `development_repair` (revisions 6 and 7). How would you like to "
                "proceed outside `development_repair`?\n\nOptions:\n"
                "(a) Post `/upstreaming park revision=7` and open the upstream PR manually.\n"
                "(b) Update the pipeline in `riseproject-dev/porting-agent`, then resume.\n\n"
                "Recommendation: (a) to stop further `development_repair` loops, followed by (b) "
                "as a pipeline fix.")
        rec = running("development")
        out = tick(rec, [asked(rec, reason=text)])
        visible = status_ledger.render(dict(events(out)[0], sequence=7), final(out, rec),
                                       "https://example.invalid/run/1").split("<details>")[0]
        self.assertIn(
            "\n\n**Question:**\n> `/upstreaming resume revision=5` after selecting option (a) "
            "re-dispatched `development_repair` (revisions 6 and 7). How would you like to "
            "proceed outside `development_repair`?\n\n"
            "**Options:**\n\n"
            "1. Post `/upstreaming park revision=7` and open the upstream PR manually.\n"
            "2. Update the pipeline in `riseproject-dev/porting-agent`, then resume.\n\n"
            "**Recommendation:** 1 to stop further `development_repair` loops, followed by "
            "2 as a pipeline fix.\n", visible)

    def test_a_recommendation_without_options_follows_the_question(self):
        rec = running("development")
        out = tick(rec, [asked(rec, reason="QUESTION FOR A HUMAN: keep the job? "
                                           "Recommendation: keep it.")])
        visible = status_ledger.render(dict(events(out)[0], sequence=7), final(out, rec),
                                       "https://example.invalid/run/1").split("<details>")[0]
        self.assertIn("\n\n**Question:**\n> keep the job?\n\n**Recommendation:** keep it.\n",
                      visible)

    def test_the_recommendation_is_its_own_paragraph(self):
        rec = running("development")
        text = ("QUESTION FOR A HUMAN: which?\n\nOptions:\n(a) one.\n(b) two.\n\n"
                "Recommendation: Option (b), not (a); (c) is no option.")
        out = tick(rec, [asked(rec, reason=text)])
        visible = status_ledger.render(dict(events(out)[0], sequence=7), final(out, rec),
                                       "https://example.invalid/run/1").split("<details>")[0]
        self.assertIn("**Options:**\n\n1. one.\n2. two.\n\n"
                      "**Recommendation:** Option 2, not 1; (c) is no option.", visible)

    def test_numbered_options_are_listed_as_written(self):
        rec = running("development")
        text = ("QUESTION FOR A HUMAN: which?\n\nOptions:\n1. pin Python 3.12. as before.\n"
                "2. bump to v4.4.0.\n\nRecommendation: Option 2, as in (a) of the last question.")
        out = tick(rec, [asked(rec, reason=text)])
        visible = status_ledger.render(dict(events(out)[0], sequence=7), final(out, rec),
                                       "https://example.invalid/run/1").split("<details>")[0]
        self.assertIn("**Options:**\n\n1. pin Python 3.12. as before.\n2. bump to v4.4.0.\n\n"
                      "**Recommendation:** Option 2, as in (a) of the last question.", visible)

    def test_a_ci_run_named_by_its_number_links_to_the_fork(self):
        rec = running("development")
        fork = rec["fork"]["name"]
        text = ("QUESTION FOR A HUMAN: Fork CI run 123456789 failed, as on the base (run "
                "#223456789); `run 323456789` is code and "
                f"https://github.com/{fork}/actions/runs/423456789 a link. Options: (a) x (b) y")
        out = tick(rec, [asked(rec, reason=text)])
        visible = status_ledger.render(dict(events(out)[0], sequence=7), final(out, rec),
                                       "https://example.invalid/run/1").split("<details>")[0]
        self.assertIn(f"Fork CI [run 123456789](https://github.com/{fork}/actions/runs/123456789)"
                      " failed", visible)
        self.assertIn(f"([run 223456789](https://github.com/{fork}/actions/runs/223456789))",
                      visible)
        self.assertIn("`run 323456789`", visible)
        self.assertIn(f"[run 423456789](https://github.com/{fork}/actions/runs/423456789) a link",
                      visible)

    def test_the_question_is_a_quoted_block_of_markdown(self):
        # The question recorded as question-movermeyer--backports.datetime_fromisoformat--83-r2-
        # 50217609875, shortened: paragraphs and a list, which the entry once
        # joined into one line.
        rec = running("development")
        fork = rec["fork"]["name"]
        text = ("QUESTION FOR A HUMAN: All three fork CI failures are *pre-existing*. "
                "How should we proceed?\n\n\n"
                "Failures on ce35fb9:\n"
                f"- lint (https://github.com/{fork}/actions/runs/49966695296): **unpinned**.\n"
                "  - nested <b> @someone\n\n"
                "```text\nerror: <x>  see https://evil.example/log @dev\n```\n\n"
                "Options:\n1. disable the jobs.\n2. skip fork CI.\n\n"
                "Recommendation: Option 2.")
        out = tick(rec, [asked(rec, reason=text)])
        visible = status_ledger.render(dict(events(out)[0], sequence=7), final(out, rec),
                                       "https://example.invalid/run/1").split("<details>")[0]
        self.assertIn(
            "\n\n**Question:**\n"
            "> All three fork CI failures are *pre-existing*. How should we proceed?\n"
            ">\n"
            "> Failures on ce35fb9:\n"
            f"> - lint ([run 49966695296](https://github.com/{fork}/actions/runs/49966695296)):"
            " **unpinned**.\n"
            ">   - nested &lt;b&gt; [`@someone`](https://github.com/someone)\n"
            ">\n"
            "> ```text\n"
            "> error: <x> see link @dev\n"
            "> ```\n\n"
            "**Options:**\n\n1. disable the jobs.\n2. skip fork CI.\n\n"
            "**Recommendation:** Option 2.\n", visible)

    def test_the_question_cannot_render(self):
        rec = running("development")
        evil = "QUESTION FOR A HUMAN: <!-- x --> `code` <script>alert(1)</script> Options: (a) y"
        out = tick(rec, [asked(rec, reason=evil)])
        text = status_ledger.render(dict(events(out)[0], sequence=7), final(out, rec),
                                    "https://example.invalid/run/1")
        visible = text.split("<details>")[0]
        self.assertNotIn("<!--", visible)
        self.assertNotIn("<script>", visible)
        self.assertIn("&lt;script&gt;", visible)
        self.assertIn("`code`", visible)   # recorded Markdown renders
        self.assertIn("**Question:**\n> ", visible)

    def test_mentions_and_references_notify_nothing(self):
        rec = running("development")
        text = "QUESTION FOR A HUMAN: ask @someone about #12 and a/b#3, mail x@y.z? *x* (a) one (e) two (b) three"
        out = tick(rec, [asked(rec, reason=text)])
        visible = status_ledger.render(dict(events(out)[0], sequence=7), final(out, rec),
                                       "https://example.invalid/run/1").split("<details>")[0]
        self.assertIn("`@someone`", visible)
        self.assertIn("[`example/proj#12`](https://github.com/example/proj/issues/12)", visible)
        self.assertIn("`a/b#3`", visible)
        self.assertIn("x@y.z", visible)
        self.assertNotIn("`@y", visible)
        self.assertIn(" *x*\n", visible)   # emphasis renders
        self.assertIn("1. one (e) two\n2. three", visible)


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
        # No failed_tasks was spent while the human was asked.
        self.assertEqual(out.record["budget"]["failed_tasks"],
                         rec["budget"]["failed_tasks"])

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
        answer = {"evidence_id": "conversation-1", "kind": "conversation",
                  "contribution_id": rec["contribution_id"], "collected_at": NOW,
                  "schema_version": 1, "policy_version": "t", "summary": "x",
                  "data": {"schema_version": 1, "items": [], "lists": {}}}
        _items, timeline, sources, _plans = task_history._entries(
            rec, {question["evidence_id"]: question, "conversation-1": answer})
        entries = [e for e in timeline if e["kind"] == "worker_question"]
        self.assertEqual(len(entries), 1)
        self.assertIn("QUESTION FOR A HUMAN", entries[0]["question"])
        self.assertIn(question["evidence_id"], sources)


class TestTheIssue(unittest.TestCase):
    def test_a_wait_has_the_status_of_its_phase(self):
        waiting = running("development")
        waiting.update(activity="waiting_human", active_task=None,
                       pending_human_action={"kind": "answer_question", "requested_at": NOW,
                                             "reminded_at": None, "escalated_at": None,
                                             "counter": None})
        self.assertEqual(issue_status.desired(waiting), (issue_status.IN_PROGRESS, frozenset()))
        self.assertEqual(issue_status.desired(dict(waiting, paused=True))[0], issue_status.IN_PROGRESS)
        review = dict(waiting, phase="upstream_review")
        self.assertEqual(issue_status.desired(review)[0], issue_status.IN_REVIEW)

    def test_leaving_parked_removes_the_label_and_reopens_the_issue(self):
        record = json.loads((FIXTURE / "record.json").read_text())
        self.assertEqual(issue_status.desired(record)[1], frozenset({issue_status.PARKED_LABEL}))
        waiting_for_answer = dict(record, phase="development", activity="waiting_human",
                        parked_reason=None, previous_phase=None,
                        pending_human_action={"kind": "answer_question", "requested_at": NOW,
                                              "reminded_at": None, "escalated_at": None,
                                              "counter": None})
        self.assertIsNone(engine.state_problem(waiting_for_answer))
        self.assertEqual(issue_status.desired(waiting_for_answer),
                         (issue_status.IN_PROGRESS, frozenset()))
        issue = {"number": 12, "labels": [{"name": "upstreaming-request"},
                                          {"name": issue_status.PARKED_LABEL}],
                 "state": "closed", "status": {"category": "not_planned", "name": "Not planned"},
                 # The links footer is already the record's: no description write.
                 "body": issue_links.with_footer("", waiting_for_answer)}
        api = _Api({12: issue})
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / ".state/contributions"
            path.mkdir(parents=True)
            (path / f"{NAME}.json").write_text(json.dumps(waiting_for_answer))
            receipts = issue_status.project(root, api, emit=lambda _line: None)
        self.assertEqual(receipts[0]["result"], "status_set")
        self.assertEqual(receipts[0]["labels_removed"], [issue_status.PARKED_LABEL])
        self.assertEqual(api.deleted, [issue_status.PARKED_LABEL])
        self.assertEqual(api.patched, [{"status": issue_status.IN_PROGRESS}])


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

    def graphql(self, query, variables):
        # The project status is tested in `test_issue_status`.
        raise issue_status.StatusError("no project")


if __name__ == "__main__":
    unittest.main()
