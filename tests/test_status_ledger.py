# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Lifecycle issue ledger entries are concise, append-only and App-authored."""
import itertools
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pipeline import engine, lifecycle, status_ledger
from tests.helpers import NOW, SHA_A, awaiting_submission, contribution, take


class FakeApi:
    def __init__(self):
        self.calls = []
        self.comment = None

    def request(self, method, path, body=None):
        self.calls.append((method, path, body))
        if path.endswith("?per_page=100"):
            return []
        if method == "POST":
            self.comment = {"id": 7, "body": body["body"], "html_url": "https://github.com/x",
                            "user": {"login": "riseproject-dev[bot]"}}
        return self.comment


class TestStatusLedger(unittest.TestCase):
    def records(self, root: Path):
        old = contribution(phase="queued", activity="idle", revision=0)
        new = dict(old, phase="parked", activity="idle", revision=1, parked_reason="No patch", updated_at=NOW)
        event = lifecycle._event(old, new, "plan_parked", "observation", "plan-1", NOW, True)
        event["sequence"] = 3
        cpath = root / ".state/contributions/example--proj--12.json"
        epath = root / ".state/events/example--proj--12/00000003.json"
        cpath.parent.mkdir(parents=True); epath.parent.mkdir(parents=True)
        cpath.write_text(json.dumps(new)); epath.write_text(json.dumps(event))
        return new, event, str(epath.relative_to(root))

    def test_render_has_a_short_entry_and_folds_the_details_and_prefilled_commands(self):
        record = contribution(phase="parked", activity="idle", revision=4, parked_reason="No patch")
        event = lifecycle._event(record, record, "plan_parked", "observation", "d", NOW, False)
        event["sequence"] = 2
        body = status_ledger.render(event, record, "https://github.com/run")
        shown, folded = body.split("<details>\n<summary>Details</summary>")
        self.assertIn("**Your action:** Nothing to do. To start again, post this command:\n\n"
                      '```text\n/upstreaming refresh revision=4 reason="..."\n```', shown)
        self.assertIn("- Reason: No patch.", shown)
        # The short entry names no state, verb, or run.
        for technical in ("parked.idle", "plan_parked", "Workflow run", "r4"):
            self.assertNotIn(technical, shown)
        self.assertLess(len(shown), 400)
        self.assertEqual(body.count("<details>"), 1)
        self.assertIn("**Upstreaming r4 \u00b7 parked/idle** -- ", folded)
        self.assertIn("[Workflow run](https://github.com/run)", folded)
        self.assertIn("Possible next commands:", folded)
        self.assertIn("/upstreaming refresh revision=4 class=configuration_integration", folded)
        self.assertIn('/upstreaming refresh revision=4 reason="..."', folded)
        self.assertNotIn("/upstreaming resume", body)
        self.assertNotIn("force-develop", body)
        self.assertTrue(body.endswith("<!-- upstreaming-ledger:example--proj/12:2 -->"))

    def test_parked_offers_the_refresh_and_its_override(self):
        for paused in (False, True):
            record = contribution(phase="parked", activity="idle", revision=4, parked_reason="x",
                                  previous_phase="development", paused=paused,
                                  paused_at=NOW if paused else None,
                                  paused_by="human" if paused else None)
            with self.subTest(paused=paused):
                lines = status_ledger._command_lines(record)
                self.assertIn('/upstreaming refresh revision=4 reason="..."', lines)
                self.assertTrue(any(line.startswith("/upstreaming refresh revision=4 class=")
                                    for line in lines), lines)
                # A resume only ends a pause in `parked.idle`.
                self.assertEqual(any(line.startswith("/upstreaming resume") for line in lines),
                                 paused)

    def test_an_explanation_on_the_upstream_pr_quotes_the_comment(self):
        from tests import test_upstream_review_table as review
        from tests.helpers import policy
        rec = review.record("waiting_ci_or_review")
        explained = take(
            rec, "record_explanation", policy=policy(), now=NOW, cause_id="inquiry-1",
            facts={"explanation_inquiry"},
            values={"processed_review_ids": [], "processed_review_comment_ids": [],
                    "processed_pr_conversation_comment_ids": [88]},
            details={"comments": [{"url": "https://github.com/o/r/pull/1#issuecomment-88",
                                   "body": "Why `riscv64` only? <!-- x --> @someone [l](u)"}]})
        self.assertTrue(explained.accepted, explained.reason)
        body = status_ledger.render(dict(explained.event, sequence=24), explained.record,
                                    "https://github.com/run")
        self.assertTrue(body.startswith("A comment on the pull request was recorded as a question."))
        self.assertIn("**Your action:** Nothing to do.", body)
        self.assertIn("`record_explanation` by observation: authorized explanation-only inquiry.",
                      body)
        # The comment is quoted as readable Markdown: its code span renders,
        # the mention notifies no one, and the link to another site is text.
        self.assertIn("> Why `riscv64` only? x [`@someone`](https://github.com/someone) l", body)
        self.assertIn("([comment](https://github.com/o/r/pull/1#issuecomment-88))", body)
        self.assertEqual(body.count("<!--"), 1)   # only the ledger marker

    def test_gate_review_rows_render_what_they_did(self):
        from tests.helpers import awaiting_submission, policy
        gate = awaiting_submission()
        reviewed = take(
            gate, "record_actionable_review", policy=policy(), now=NOW, cause_id="review-1",
            facts={"actionable_review", "candidate_head_not_failed"},
            values={"pending_feedback_evidence_ids": ["review-1"], "processed_review_ids": [1],
                    "processed_review_comment_ids": [],
                    "processed_pr_conversation_comment_ids": []})
        body = status_ledger.render(dict(reviewed.event, sequence=25), reviewed.record,
                                    "https://github.com/run")
        self.assertIn("**Upstreaming r1 \u00b7 development/fix_needed**", body)
        self.assertIn("`record_actionable_review` by observation: authorized actionable review "
                      "feedback", body)
        self.assertIn("Now `development.fix_needed`: "
                      + lifecycle.LIFECYCLE["development.fix_needed"].description, body)
        self.assertNotIn(chr(0x2014), body)

    def test_development_pr_ledger_offers_plan_refresh(self):
        record = contribution(phase="development", activity="fix_needed", revision=7)
        event = lifecycle._event(record, record, "activity", "observation", None, NOW, False)
        event["sequence"] = 8
        body = status_ledger.render(event, record, "https://github.com/run")
        self.assertIn('/upstreaming refresh revision=7 reason="..."', body)

    def test_closed_ledger_offers_no_command(self):
        from tests.helpers import policy
        parked = contribution(phase="parked", activity="idle", revision=8, parked_reason="x",
                              previous_phase="development")
        out = take(parked, "abandon", policy=policy(), now=NOW, cause_id="c",
                                      command=__import__("pipeline.commands", fromlist=["parse"]).parse(
                                          '/upstreaming abandon revision=8 reason="done"'))
        self.assertTrue(out.accepted, out.reason)
        body = status_ledger.render(dict(out.event, sequence=9), out.record,
                                    "https://github.com/run")
        self.assertIn("r8 · closed/idle", body)
        self.assertIn("`abandon` by the command `/upstreaming abandon`", body)
        self.assertIn("Now `closed.idle`: " + lifecycle.LIFECYCLE["closed.idle"].description, body)
        self.assertNotIn("Possible next commands", body)
        self.assertNotIn("/upstreaming abandon revision", body)

    def test_ledger_never_offers_a_retired_command(self):
        """In every admitted state, paused or not, the offered commands are
        commands of the grammar, never retired, and each parses."""
        from pipeline import commands
        states = sorted(set(lifecycle.LIFECYCLE))
        for state, paused in itertools.product(states, (False, True)):
            phase, activity = state.split(".")
            record = contribution(phase=phase, activity=activity, revision=3,
                                  clean_head_sha=SHA_A, paused=paused,
                                  handoff_request={"command_id": "x", "head": SHA_A,
                                                   "revision": 3})
            with self.subTest(state=state, paused=paused):
                for line in status_ledger._command_lines(record):
                    verb = line.split()[1]
                    self.assertNotIn(verb, commands.RETIRED)
                    self.assertIn(verb, commands.GRAMMAR)
                    parsed = commands.parse(line.replace("...", "x")
                                            .replace("NUMBER_OR_URL", "9"))
                    if verb not in ("pause", "park", "resume") or state in lifecycle.LIFECYCLE:
                        # Every other offer is a command the table takes here.
                        self.assertTrue(engine.command_verbs(record, parsed), line)
                if state == "closed.idle" and not paused:
                    self.assertEqual(status_ledger._command_lines(record), [])

    def test_an_admission_override_is_shown_as_data(self):
        parked = contribution(phase="parked", activity="idle", revision=8, parked_reason="x")
        record = dict(parked, phase="queued", revision=9, admission_override={
            "class": "optimized_backend", "paths": ["setup.py"], "reason": "r"})
        event = lifecycle._event(parked, record, "restart_generation", "command", "c", NOW, True)
        event["sequence"] = 9
        event["details"] = {"verb": "restart_generation", "from_state": "parked.idle",
                            "to_state": "queued.idle",
                            "admission_override": record["admission_override"]}
        body = status_ledger.render(event, record, "https://github.com/run")
        self.assertIn("`restart_generation` by the command `/upstreaming refresh`", body)
        self.assertIn("Admission override: class `optimized_backend`, paths `setup.py`.", body)
        closed = contribution(phase="closed", activity="idle", terminal_reason="no_work")
        before = dict(closed, phase="planning", activity="agent_running")
        event = lifecycle._event(before, closed, "close_planning", "result", "1", NOW, False)
        event["sequence"] = 11
        event["details"] = {"verb": "close_planning", "from_state": "planning.agent_running",
                            "to_state": "closed.idle", "admission_override_not_applied": True}
        body = status_ledger.render(event, closed, "https://github.com/run")
        self.assertIn("`close_planning` by the Result of a requested task: verified plan "
                      "decision close; PyPI serves riscv64", body)
        self.assertIn("The recorded admission override was not applied", body)

    def test_a_close_shows_the_pypi_finding_quoted(self):
        closed = contribution(phase="closed", activity="idle", terminal_reason="already_released")
        before = dict(closed, phase="planning", activity="agent_running")
        event = lifecycle._event(before, closed, "close_planning", "result", "1", NOW, False)
        event["sequence"] = 11
        wheel = "proj-2.4.1-cp312-cp312-manylinux_2_39_riscv64.whl"
        event["details"] = {"verb": "close_planning", "from_state": "planning.agent_running",
                            "to_state": "closed.idle", "rationale": "`ignore` <!-- x -->",
                            "pypi": {"proj": {"version": "2.4.1", "served_by": "riscv64",
                                              "wheel": wheel},
                                     "proj-data": {"version": "1.0", "served_by": "pure",
                                                   "wheel": "proj_data-1.0-py3-none-any.whl"}}}
        body = status_ledger.render(event, closed, "https://github.com/run")
        self.assertIn(f"PyPI: `proj 2.4.1` (riscv64 wheel `{wheel}`); "
                      "`proj-data 1.0` (pure-Python wheels only).", body)
        # The plan's rationale is not rendered as trusted text.
        self.assertNotIn("ignore", body)
        # A hostile value in the finding is quoted, and shown whole.
        event["details"]["pypi"] = {"proj": {"version": "`x` <!--", "served_by": "riscv64",
                                             "wheel": "w" * 500 + "`\n# heading"}}
        body = status_ledger.render(event, closed, "https://github.com/run")
        line = body[body.index("PyPI: "):].split("\n")[0]
        self.assertNotIn("<!--", line)
        self.assertEqual(line.count("`"), 4)
        self.assertIn("w" * 500 + "' # heading`", line)


    def test_publish_appends_one_app_authored_comment_for_written_event(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); _record, _event, path = self.records(root); api = FakeApi()
            with patch("pipeline.status_ledger.Api", return_value=api):
                receipts = status_ledger.publish(root, {"written": [path]}, "token", "https://github.com/run")
            self.assertEqual(receipts[0]["status"], "created")
            self.assertEqual([call[0] for call in api.calls], ["GET", "POST", "GET"])
            self.assertIn("Upstreaming r1", api.comment["body"])

    def test_publish_links_each_evidence_record_the_entry_names(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); record, _event, path = self.records(root); api = FakeApi()
            cpath = root / ".state/contributions/example--proj--12.json"
            cpath.write_text(json.dumps(dict(record, parked_reason="No patch, see [plan-1] and plan-2")))
            (root / ".state/evidence").mkdir()
            (root / ".state/evidence/plan-1.json").write_text("{}")
            with patch("pipeline.status_ledger.Api", return_value=api):
                status_ledger.publish(root, {"written": [path]}, "token", "https://github.com/run")
            self.assertIn("see [[`plan-1`](https://github.com/riseproject-dev/porting-agent/blob/main/"
                          ".state/evidence/plan-1.json)] and plan-2", api.comment["body"])

    def test_next_tick_backfills_event_after_post_commit_projection_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.records(root)
            api = FakeApi()
            with patch("pipeline.status_ledger.Api", return_value=api):
                receipts = status_ledger.publish(
                    root, {"written": []}, "token", "https://github.com/run-2"
                )
        self.assertEqual(receipts[0]["status"], "created")
        self.assertIn("run-2", api.comment["body"])


class PostedApi(FakeApi):
    """An issue that already carries ``comments``."""

    def __init__(self, comments):
        super().__init__()
        self.posted = comments

    def request(self, method, path, body=None):
        if path.endswith("?per_page=100"):
            self.calls.append((method, path, body))
            return list(self.posted)
        return super().request(method, path, body)


def table_event(verb, source, target, *, sequence=1, bumped=False, to=None):
    return {"schema_version": 1, "contribution_id": "example--proj/12", "sequence": sequence,
            "at": NOW, "kind": verb, "from": {}, "to": dict(to or {}),
            "cause": {"type": "tick", "id": None}, "revision_bumped": bumped,
            "details": {"verb": verb, "from_state": source, "to_state": target}}


class TestOnlyHumanStepsReachTheIssue(unittest.TestCase):
    """The tracking issue receives the events that need a human; the
    lifecycle table decides which."""

    def notifies(self, event):
        (source, target), = status_ledger.event_states([event])
        return status_ledger.notifies(event, source, target)

    def test_every_table_edge_posts_by_the_kind_of_its_destination(self):
        human = set(lifecycle.REMINDER_KINDS)
        for edge in lifecycle.table_edges():
            with self.subTest(edge=edge[:3]):
                kind = lifecycle.LIFECYCLE[edge.target].kind
                bumped = edge.transition.effects.revision == "bump"
                event = table_event(edge.verb, edge.source, edge.target, bumped=bumped)
                entered = edge.source != edge.target
                expected = (edge.verb in status_ledger.REMINDER_VERBS
                            or edge.verb in status_ledger.NOTICE_VERBS
                            or edge.verb in status_ledger.UNAVAILABLE_KINDS
                            or (edge.verb not in status_ledger.OWN_COMMENT_VERBS
                                and kind in human and (entered or bumped))
                            or (kind in ("generation_end", "terminal") and entered))
                self.assertEqual(self.notifies(event), expected)

    def test_the_posted_package_is_the_entry_of_its_wait(self):
        """The package comment says what to do; no entry repeats it, and the
        reminders of the wait are still posted."""
        event = table_event("confirm_submission_package", "handoff.preparing",
                            "handoff.waiting_upstream_pr")
        self.assertFalse(self.notifies(event))
        reminder = table_event("record_reminder", "handoff.waiting_upstream_pr",
                               "handoff.waiting_upstream_pr")
        self.assertTrue(self.notifies(reminder))

    def test_reminders_are_the_rule_of_the_human_kinds(self):
        self.assertEqual(status_ledger.REMINDER_VERBS, {"record_reminder"})
        self.assertEqual(set(lifecycle.rule_states("record_reminder")),
                         {k for k, s in lifecycle.LIFECYCLE.items()
                          if s.kind in status_ledger.HUMAN_KINDS})

    def test_every_pause_setter_posts(self):
        for verb in lifecycle.FLAGS["paused"].set_by:
            with self.subTest(verb=verb):
                event = table_event(verb, "development.waiting_ci", "development.waiting_ci",
                                    to={"paused": True})
                self.assertTrue(self.notifies(event))

    def test_routine_events_stay_off_the_issue(self):
        for verb, source, target in (
                ("record_late_effect", "handoff.awaiting_submission", "handoff.awaiting_submission"),
                ("record_explanation", "upstream_review.waiting_ci_or_review",
                 "upstream_review.waiting_ci_or_review"),
                ("request_patch", "development.fix_needed", "development.agent_running"),
                ("record_pushed_patch", "development.agent_running", "development.waiting_ci"),
                ("request_ci_rerun", "development.agent_running", "development.waiting_ci"),
                ("rerun_interrupted_ci", "development.waiting_ci", "development.waiting_ci"),
                ("return_for_feedback", "development.waiting_ci", "development.fix_needed"),
                ("ci_rerun_recorded", "development.waiting_ci", "development.waiting_ci")):
            with self.subTest(verb=verb):
                self.assertFalse(self.notifies(table_event(verb, source, target)))

    def test_interrupted_ci_waits_for_a_human_with_an_entry_and_reminders(self):
        """`exhaust_test_reruns` posts the wait with its pending
        action, and the wait gets the reminders of every human wait."""
        event = table_event("exhaust_test_reruns", "development.waiting_ci",
                            "development.waiting_human")
        self.assertTrue(self.notifies(event))
        record = contribution(activity="waiting_human", pending_human_action={
            "kind": "ci_interrupted", "requested_at": NOW, "reminded_at": None,
            "escalated_at": None, "counter": "test_reruns"})
        text = status_ledger.table_message(event, record)
        self.assertIn("Pending human action: `ci_interrupted`", text)
        self.assertIn("development.waiting_human", lifecycle.rule_states("record_reminder"))
        reminder = table_event("record_reminder", "development.waiting_human",
                               "development.waiting_human")
        self.assertTrue(self.notifies(reminder))
        self.assertIn("ci_rerun_recorded", status_ledger.RECORDED_KINDS)

    def test_closure_park_and_gate_post(self):
        for verb, source, target in (
                ("abandon", "parked.idle", "closed.idle"),
                ("park_contribution", "development.waiting_ci", "parked.idle"),
                ("nominate_for_handoff", "development.waiting_ci", "handoff.awaiting_submission"),
                ("exhaust_task_total", "development.fix_needed", "development.waiting_human")):
            with self.subTest(verb=verb):
                self.assertTrue(self.notifies(table_event(verb, source, target)))

    def test_resume_of_a_paused_human_wait_posts_its_new_revision(self):
        event = table_event("resume_pause", "development.waiting_human",
                            "development.waiting_human", bumped=True, to={"paused": False})
        self.assertTrue(self.notifies(event))

    def test_older_events_are_placed_by_folding_their_changed_fields(self):
        events = [
            {"sequence": 0, "kind": "intake:accepted", "from": {}, "to": {"phase": "queued"}},
            {"sequence": 1, "kind": "fork_provisioned", "from": {"phase": "provisioning"},
             "to": {"phase": "development"}},
            {"sequence": 2, "kind": "activity", "from": {"activity": "waiting_capacity"},
             "to": {"activity": "waiting_human"}},
            {"sequence": 3, "kind": "plan_parked", "from": {}, "to": {"phase": "parked"}},
        ]
        states = status_ledger.event_states(events)
        self.assertEqual(states[2], ("development.waiting_capacity", "development.waiting_human"))
        self.assertEqual([status_ledger.notifies(e, *s) for e, s in zip(events, states)],
                         [False, False, True, True])

    def write(self, root, record, events):
        cid = record["contribution_id"].replace("/", "--")
        (root / ".state/contributions").mkdir(parents=True, exist_ok=True)
        (root / ".state/contributions" / f"{cid}.json").write_text(json.dumps(record))
        directory = root / ".state/events" / cid
        directory.mkdir(parents=True, exist_ok=True)
        paths = []
        for event in events:
            path = directory / f"{event['sequence']:08d}.json"
            path.write_text(json.dumps(event))
            paths.append(str(path.relative_to(root)))
        return paths

    def test_publish_reports_status_page_only_events_without_any_request(self):
        record = contribution(phase="development", activity="agent_running", revision=3)
        event = table_event("request_patch", "development.fix_needed", "development.agent_running")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            paths = self.write(root, record, [event])
            api = FakeApi()
            with patch("pipeline.status_ledger.Api", return_value=api):
                for _tick in range(2):
                    receipts = status_ledger.publish(root, {"written": paths}, "token", "run")
                    self.assertEqual(receipts, [{"event": paths[0], "status": "status_page_only"}])
        self.assertEqual(api.calls, [])

    def test_an_already_posted_event_is_not_posted_again_and_a_reminder_is(self):
        from tests.helpers import awaiting_submission, policy
        record = awaiting_submission(revision=6)
        gate = table_event("nominate_for_handoff", "development.waiting_ci",
                           "handoff.awaiting_submission", sequence=0, bumped=True)
        late = table_event("record_late_effect", "handoff.awaiting_submission",
                           "handoff.awaiting_submission", sequence=1)
        reminder = take(record, "record_reminder", policy=policy(),
                                           now="2026-11-30T12:00:00+00:00", cause_id="reminder-6")
        self.assertTrue(reminder.accepted)
        reminder_event = dict(reminder.event, sequence=2)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            paths = self.write(root, reminder.record, [gate, late, reminder_event])
            posted = {"id": 1, "user": {"login": "riseproject-dev[bot]"},
                      "body": "x <!-- upstreaming-ledger:example--proj/12:0 -->"}
            api = PostedApi([posted])
            with patch("pipeline.status_ledger.Api", return_value=api):
                receipts = status_ledger.publish(root, {"written": paths}, "token", "run")
        self.assertEqual([r["status"] for r in receipts], ["existing", "status_page_only", "created"])
        self.assertEqual([c[0] for c in api.calls], ["GET", "POST", "GET"])
        self.assertIn("<!-- upstreaming-ledger:example--proj/12:2 -->", api.comment["body"])
        self.assertIn("`record_reminder` by the controller", api.comment["body"])


class TestWordingIsTheTable(unittest.TestCase):
    """Every entry of a table event is generated from the row it took and
    the state it led to; no verb has hand-written wording."""

    def test_every_row_renders_its_verb_guards_description_and_state(self):
        for edge in lifecycle.table_edges():
            t = edge.transition
            phase, activity = edge.target.split(".")
            record = contribution(phase=phase, activity=activity, revision=2)
            event = table_event(edge.verb, edge.source, edge.target)
            with self.subTest(edge=edge[:3]):
                text = status_ledger.table_message(event, record)
                self.assertTrue(text.startswith(f"`{edge.verb}` "))
                for guard in t.guard:
                    if guard not in status_ledger.GENERIC_GUARDS:
                        self.assertIn(guard, text)
                if t.description:
                    self.assertIn(t.description.rstrip("."), text)
                self.assertIn(lifecycle.LIFECYCLE[edge.target].description.rstrip("."), text)
                for entry in t.effects.sets:
                    name, literal, value = entry.partition("=")
                    if name == "pending_human_action" and literal:
                        self.assertIn(f"Pending human action: `{value}`", text)
                if t.charges:
                    self.assertIn(", ".join(f"`{c}`" for c in t.charges), text)
                self.assertNotIn(chr(0x2014), text)
                self.assertTrue(engine.resolve(edge.source, edge.verb))

    def test_every_flag_verb_renders_from_the_table(self):
        for flag in lifecycle.FLAGS.values():
            for verb, t in (*flag.set_by.items(), *flag.cleared_by.items()):
                with self.subTest(verb=verb):
                    event = table_event(verb, "development.waiting_ci", "development.waiting_ci")
                    text = status_ledger.table_message(event, contribution())
                    self.assertTrue(text.startswith(f"`{verb}` "))
                    if t.description:
                        self.assertIn(t.description.rstrip("."), text)

    def test_only_events_outside_the_table_have_fixed_wording(self):
        self.assertFalse(set(status_ledger.RECORDED_KINDS) & engine.table_verbs())
        self.assertFalse(hasattr(status_ledger, "MESSAGES"))

    def test_returning_for_feedback_renders_from_the_row_with_ids_only(self):
        event = table_event("return_for_feedback", "development.waiting_ci",
                            "development.fix_needed")
        event["details"].update(evidence_id="ci-1-2-1", head=SHA_A,
                                feedback=["review-1", "review-2"])
        record = contribution(phase="development", activity="fix_needed",
                              pending_feedback_evidence_ids=["review-1", "review-2"])
        body = status_ledger.render(event, record, "https://github.com/run")
        self.assertIn("`return_for_feedback` ", body)
        self.assertIn(lifecycle.FEEDBACK_OR_UNMET, body)
        self.assertIn("Now `development.fix_needed`", body)
        self.assertNotIn("review-1", body)
        self.assertNotIn(chr(0x2014), body)

    def test_the_development_pr_rows_render_trusted_values_only(self):
        event = table_event("open_development_pr", "development.waiting_ci",
                            "development.waiting_ci")
        event["details"].update(pr_number=4)
        body = status_ledger.render(event, contribution(), "https://github.com/run")
        self.assertIn("`open_development_pr` by the controller", body)
        self.assertIn("Development PR [`riseproject-upstreaming/proj#4`](https://github.com/riseproject-upstreaming/proj/pull/4).", body)
        waiting = contribution(activity="waiting_human", pending_human_action={
            "kind": lifecycle.DEVELOPMENT_PR_NOT_OPENED, "requested_at": NOW,
            "reminded_at": None, "escalated_at": None, "counter": "github_failures"})
        # The one exhaustion verb of failed GitHub calls names what kept
        # failing in its event; an event written before the counters were
        # merged names it by its verb.
        current = table_event("exhaust_github_failures", "development.fix_needed",
                              "development.waiting_human")
        current["details"].update(pending_human_action=lifecycle.DEVELOPMENT_PR_NOT_OPENED,
                                  github_failures=3)
        historic = table_event("exhaust_development_pr_launches", "development.fix_needed",
                               "development.waiting_human")
        historic["details"].update(github_calls=3)
        for event in (current, historic):
            with self.subTest(kind=event["kind"]):
                self.assertEqual(status_ledger.failed_step(event),
                                 lifecycle.DEVELOPMENT_PR_NOT_OPENED)
                body = status_ledger.render(event, waiting, "https://github.com/run")
                self.assertIn("`exhaust_github_failures` by the controller", body)
                self.assertIn(
                    "could not open the development PR and read it back after 3 tries", body)
                self.assertIn("Read the failed `Controller` runs of the control repository", body)
                self.assertIn("`/upstreaming resume`", body)
                self.assertNotIn("resolve-operation", body)
                self.assertNotIn("`Development PR", body)
        # The exhaustion of another step is not worded as a development PR.
        other = table_event("exhaust_github_failures", "handoff.preparing",
                            "handoff.waiting_human")
        other["details"].update(pending_human_action="submission_comment_failed",
                                github_failures=3)
        self.assertEqual(status_ledger.failed_step(other), "submission_comment_failed")
        self.assertNotIn("could not open the development PR",
                         status_ledger.table_message(other, awaiting_submission(
                             activity="waiting_human", pending_human_action={
                                 "kind": "submission_comment_failed", "requested_at": NOW,
                                 "reminded_at": None, "escalated_at": None,
                                 "counter": "github_failures"})))
        self.assertIsNone(status_ledger.failed_step(
            table_event("open_development_pr", "development.waiting_ci",
                        "development.waiting_ci")))
        # A count that is not a number is never rendered.
        event = current
        event["details"]["github_failures"] = "<b>`x`</b>"
        body = status_ledger.render(event, waiting, "https://github.com/run")
        self.assertNotIn("<b>", body.split("<details>")[0])
        self.assertIn("read it back. Read the failed `Controller` runs", body)
        reminder = table_event("record_reminder", "development.waiting_human",
                               "development.waiting_human")
        reminder["details"].update(pending_human_action=lifecycle.DEVELOPMENT_PR_NOT_OPENED,
                                   github_failures=3)
        body = status_ledger.render(reminder, waiting, "https://github.com/run")
        self.assertIn("Read the failed `Controller` runs of the control repository", body)

    def test_the_handoff_failures_name_the_controller_runs(self):
        for pending in ("upstream_branch_failed", "submission_comment_failed"):
            with self.subTest(pending=pending):
                _what, action = status_ledger.PENDING_ENTRIES[pending]
                text = " ".join(t for t, _verb in action.choices)
                self.assertIn("Read the failed controller runs", text)
                self.assertNotIn("handoff runs", text)
        # CI that cannot run on the clean head names both ways out of the wait,
        # and each is a command the table accepts there.
        _what, action = status_ledger.PENDING_ENTRIES["clean_head_ci_missing"]
        verbs = [verb for _t, verb in action.choices]
        self.assertEqual(verbs, ["resume", "refresh"])
        for verb in verbs:
            self.assertIn("handoff.waiting_human", engine.command_states(verb))
        # The words of the counters are those of the four the table has.
        self.assertEqual(set(status_ledger.BUDGET_WORDS), set(lifecycle.BUDGETS))
        self.assertEqual(status_ledger.BUDGET_WORDS["github_failures"],
                         "tries of GitHub calls and reads")

    def test_a_provisioning_failure_renders_a_fixed_sentence_per_code(self):
        from pipeline import provisioning
        self.assertEqual(set(status_ledger.PROVISIONING_FAILURE_GUIDANCE),
                         set(provisioning.FAILURES))
        waiting = contribution(phase="queued", activity="waiting_human", fork=None,
                               pending_human_action={
                                   "kind": status_ledger.PROVISIONING_FAILED, "requested_at": NOW,
                                   "reminded_at": None, "escalated_at": None, "counter": None})
        for code, sentence in status_ledger.PROVISIONING_FAILURE_GUIDANCE.items():
            event = table_event("require_provisioning_intervention", "queued.provisioning",
                                "queued.waiting_human")
            event["details"].update(failure=code, reason="@everyone **x**")
            with self.subTest(code=code):
                body = status_ledger.render(event, waiting, "https://github.com/run")
                self.assertIn(sentence, body)
                self.assertIn("Read the `Controller` run of the control repository", body)
                self.assertIn("`/upstreaming park`", body)
                self.assertNotIn("@everyone", body)
        # An unknown code renders the sentence of `other`, never itself.
        event["details"].update(failure="<b>x</b>")
        body = status_ledger.render(event, waiting, "https://github.com/run")
        self.assertNotIn("<b>", body.split("<details>")[0])
        self.assertIn(status_ledger.PROVISIONING_FAILURE_GUIDANCE["other"], body)
        # A reminder repeats the wait without a code, and names no cause.
        reminder = table_event("record_reminder", "queued.waiting_human",
                               "queued.waiting_human")
        reminder["details"].update(pending_human_action=status_ledger.PROVISIONING_FAILED)
        body = status_ledger.render(reminder, waiting, "https://github.com/run")
        self.assertIn("Read the `Controller` run of the control repository", body)
        for sentence in status_ledger.PROVISIONING_FAILURE_GUIDANCE.values():
            self.assertNotIn(sentence, body)

    def test_an_exhausted_repair_budget_in_development_asks_what_to_try_next(self):
        waiting = contribution(phase="development", activity="waiting_human",
                               pending_human_action={
                                   "kind": "repair_budget_exhausted", "requested_at": NOW,
                                   "reminded_at": None, "escalated_at": None,
                                   "counter": "failed_tasks"})
        event = table_event("exhaust_failed_tasks", "development.fix_needed",
                            "development.waiting_human")
        event["details"].update(counter="failed_tasks", count=3, limit=3)
        body = status_ledger.render(event, waiting, "https://github.com/run")
        visible = body.split("<details>")[0]
        self.assertIn("The agent could not fix the failure in its tries.", visible)
        self.assertIn("Comment here on what to try next", visible)
        self.assertIn("/upstreaming refresh", visible)
        self.assertNotIn("upstream PR", visible)

    def test_interrupted_ci_in_development_names_a_review_for_a_series_change(self):
        waiting = contribution(phase="development", activity="waiting_human",
                               pending_human_action={
                                   "kind": "ci_interrupted", "requested_at": NOW,
                                   "reminded_at": None, "escalated_at": None,
                                   "counter": "test_reruns"})
        event = table_event("exhaust_test_reruns", "development.waiting_ci",
                            "development.waiting_human")
        event["details"].update(counter="test_reruns", count=2, limit=2)
        body = status_ledger.render(event, waiting, "https://github.com/run")
        visible = body.split("<details>")[0]
        self.assertIn("CI runs were interrupted again and again.", visible)
        self.assertIn("/upstreaming resume", visible)
        self.assertIn("to rerun the jobs", visible)
        self.assertIn("request the change in a review of [the development PR]"
                      "(https://github.com/riseproject-upstreaming/proj/pull/1): the agent then "
                      "answers it, with no command needed.", visible)

    CI = {"schema_version": 1, "evidence_id": "ci-2-777-3", "contribution_id": "example--proj/12",
          "kind": "ci", "collected_at": NOW, "summary": "ci",
          "ci": {"repository": "riseproject-upstreaming/proj", "repository_id": 2, "run_id": 777,
                 "run_attempt": 3, "workflow_path": ".github/workflows/ci.yml", "head_sha": SHA_A,
                 "jobs": [{"name": "build", "job_id": 11, "conclusion": "success"},
                          {"name": "macos-latest", "job_id": 12, "conclusion": "cancelled"},
                          {"name": "macos-15-intel", "job_id": 13, "conclusion": "cancelled"}]}}

    def waiting_for_ci(self):
        waiting = contribution(phase="development", activity="waiting_human",
                               pending_human_action={
                                   "kind": "ci_interrupted", "requested_at": NOW,
                                   "reminded_at": None, "escalated_at": None,
                                   "counter": "test_reruns"})
        event = table_event("exhaust_test_reruns", "development.waiting_ci",
                            "development.waiting_human")
        event["details"].update(evidence_id="ci-2-777-3",
                                interrupted_jobs=["macos-latest", "macos-15-intel"])
        return waiting, event

    def test_the_interrupted_jobs_are_numbered_references_defined_at_the_end(self):
        waiting, event = self.waiting_for_ci()
        body = status_ledger.render(event, waiting, "https://github.com/run", ci=(event, [self.CI]))
        visible, end = body.split("<details>")[0], body.split("</details>")[1]
        self.assertIn("- Interrupted jobs: `macos-latest` [1], `macos-15-intel` [2].", visible)
        runs = "https://github.com/riseproject-upstreaming/proj/actions/runs/777"
        self.assertIn(f"\n\n[1]: {runs}/job/12?pr=1\n[2]: {runs}/job/13?pr=1\n\n<!-- upstreaming-ledger:", end)
        self.assertNotIn("build", visible)
        # Without CI evidence, nothing is referenced.
        bare = status_ledger.render(event, waiting, "https://github.com/run")
        self.assertNotIn("[1]", bare)

    def test_a_run_without_failing_jobs_is_referenced_as_its_workflow_run(self):
        waiting, event = self.waiting_for_ci()
        event["details"].pop("interrupted_jobs")
        passed = json.loads(json.dumps(self.CI))
        for job in passed["ci"]["jobs"]:
            job["conclusion"] = "success"
        body = status_ledger.render(event, waiting, "https://github.com/run", ci=(event, [passed]))
        self.assertIn("- CI: the `ci.yml` run [1].", body)
        self.assertIn("[1]: https://github.com/riseproject-upstreaming/proj/actions/runs/777?pr=1\n", body)

    def test_a_reminder_references_the_ci_of_the_wait_it_reminds_of(self):
        waiting, event = self.waiting_for_ci()
        event.update(sequence=1, to={"activity": "waiting_human"}, revision_bumped=True)
        reminder = table_event("record_reminder", "development.waiting_human",
                               "development.waiting_human", sequence=2)
        reminder["details"].update(pending_human_action="ci_interrupted", requested_at=NOW)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            events = root / ".state/events/example--proj--12"
            events.mkdir(parents=True)
            (root / ".state/evidence").mkdir()
            (root / ".state/evidence/ci-2-777-3.json").write_text(json.dumps(self.CI))
            (root / ".state/contributions").mkdir()
            (root / ".state/contributions/example--proj--12.json").write_text(json.dumps(waiting))
            for e in (event, reminder):
                (events / f"{e['sequence']:08d}.json").write_text(json.dumps(e))
            api = FakeApi()
            with patch("pipeline.status_ledger.Api", return_value=api):
                status_ledger.publish(root, {"written": []}, "token", "https://github.com/run")
        posted = [body["body"] for method, _path, body in api.calls if method == "POST"]
        self.assertEqual(len(posted), 2)
        for body in posted:
            self.assertIn("`macos-latest` [1]", body)
            self.assertIn("[1]: https://github.com/riseproject-upstreaming/proj/actions/runs/777/job/12?pr=1",
                          body)
        self.assertTrue(posted[1].startswith("Reminder: "))

    def test_spent_provisioning_attempts_name_the_count_and_the_last_cause(self):
        from pipeline import provisioning
        self.assertEqual(set(status_ledger.PROVISIONING_TEMPORARY_GUIDANCE),
                         set(provisioning.TEMPORARY))
        waiting = contribution(phase="queued", activity="waiting_human", fork=None,
                               pending_human_action={
                                   "kind": status_ledger.PROVISIONING_EXHAUSTED,
                                   "requested_at": NOW, "reminded_at": None,
                                   "escalated_at": None, "counter": "github_failures"})
        for code, sentence in status_ledger.PROVISIONING_TEMPORARY_GUIDANCE.items():
          # The exhaustion row, and the row that recorded the same wait
          # before the counters were merged.
          for verb, named in (("exhaust_github_failures", status_ledger.PROVISIONING_EXHAUSTED),
                              ("require_provisioning_intervention", None)):
            event = table_event(verb, "queued.provisioning", "queued.waiting_human")
            event["details"].update(failure=code, attempts=3)
            if named:
                event["details"]["pending_human_action"] = named
            with self.subTest(code=code, verb=verb):
                body = status_ledger.render(event, waiting, "https://github.com/run")
                visible = body.split("<details>")[1].split("Possible next commands")[0]
                self.assertIn("The controller could not set up the fork 3 times.", visible)
                self.assertIn(f"Last cause: {sentence}", visible)
                self.assertIn("then post `/upstreaming resume`", visible)
                self.assertIn("To stop instead, post `/upstreaming park`.", visible)
                self.assertNotIn("resolve-operation operation=", visible)
                for definite in status_ledger.PROVISIONING_FAILURE_GUIDANCE.values():
                    self.assertNotIn(definite, visible)
        # A count that is not a number and a code that is not known are
        # never rendered.
        event["details"].update(failure="<b>x</b>", attempts="<b>3</b>")
        body = status_ledger.render(event, waiting, "https://github.com/run")
        self.assertNotIn("<b>", body.split("<details>")[0])
        reminder = table_event("record_reminder", "queued.waiting_human",
                               "queued.waiting_human")
        reminder["details"].update(pending_human_action=status_ledger.PROVISIONING_EXHAUSTED)
        body = status_ledger.render(reminder, waiting, "https://github.com/run")
        self.assertIn("The controller could not set up the fork repeatedly.", body)

    def test_next_commands_never_offer_the_removed_resolution(self):
        pending = {"kind": lifecycle.DEVELOPMENT_PR_NOT_OPENED, "requested_at": NOW,
                   "reminded_at": None, "escalated_at": None, "counter": "github_failures"}
        for record in (contribution(activity="waiting_human", pending_human_action=pending),
                       contribution(activity="waiting_ci", paused=True, paused_at=NOW,
                                    paused_by="human", paused_reason="x")):
            with self.subTest(state=f"{record['phase']}.{record['activity']}"):
                lines = status_ledger._table_command_lines(record)
                self.assertTrue(lines)
                self.assertFalse([line for line in lines if "resolve-operation" in line])

    def test_the_historic_development_pr_event_keeps_its_wording(self):
        record = contribution()
        event = lifecycle._event(record, record, "development_pr_created", "observation",
                                 "op-" + "a" * 24, NOW, False)
        event["sequence"] = 4
        body = status_ledger.render(event, record, "https://github.com/run")
        self.assertIn(status_ledger.RECORDED_KINDS["development_pr_created"], body)

    def test_an_unknown_kind_is_named_quoted(self):
        record = contribution()
        event = table_event("some_kind`<b>", "x", "y")
        body = status_ledger.render(event, record, "https://github.com/run")
        self.assertIn("Recorded `some_kind'<b>`.", body)


LEDGER = Path(__file__).parent / "fixtures/live-ledger"  # the live state at 9d13725, frozen


class TestTheShortEntry(unittest.TestCase):
    """The entry a human reads first: a plain line, the action, at most two
    bullets; the technical text is in one collapsed block."""

    def names(self):
        found = set(lifecycle.LIFECYCLE) | set(lifecycle.RULES)
        found |= {edge.verb for edge in lifecycle.table_edges(lifecycle.LIFECYCLE)}
        return found

    def check(self, body):
        shown, rest = body.split("<details>\n<summary>Details</summary>", 1)
        self.assertEqual(body.count("<details>"), 1)
        lines = shown.strip().splitlines()
        self.assertTrue(lines[0] and not lines[0].startswith(("*", "-", "`")), lines[0])
        self.assertTrue(any(line.startswith("**Your action:** ") for line in lines), shown)
        bullets = [line for line in lines if line.startswith("- ")]
        self.assertLessEqual(len(bullets), 2, shown)
        # No state, verb, or budget name is quoted in the short part; the
        # only code spans are commands, files, and quoted data.
        for span in re.findall(r"`([^`\n]+)`", shown):
            self.assertNotIn(span, self.names(), shown)
        for technical in ("Workflow run", "pending_human_action", "Pending human action"):
            self.assertNotIn(technical, shown)
        self.assertLess(len(shown), 900, shown)
        self.assertIn("[Workflow run](", rest)
        self.assertTrue(body.endswith("-->"))
        return shown

    def test_every_event_of_the_live_contributions_that_reaches_the_issue(self):
        events = sorted((LEDGER / "events").glob("*/*.json"))
        if not events:
            self.skipTest("no committed state")
        seen = 0
        for cid_file in sorted({path.parent.name for path in events}):
            own = [json.loads(path.read_text()) for path in events if path.parent.name == cid_file]
            frozen = json.loads((LEDGER / "contributions" / f"{cid_file}.json").read_text())
            # One of the frozen records is in a phase the table no longer
            # has; the record only shapes the entry of each event.
            record = frozen
            for event, (source, target) in zip(sorted(own, key=lambda e: e["sequence"]),
                                               status_ledger.event_states(own)):
                if not status_ledger.notifies(event, source, target):
                    continue
                shaped = dict(record)
                to_state = lifecycle.current_name((event.get("details") or {}).get("to_state"))
                if to_state and to_state in lifecycle.LIFECYCLE:
                    shaped["phase"], shaped["activity"] = to_state.split(".", 1)
                shaped["paused"] = bool((event.get("to") or {}).get("paused"))
                if shaped["paused"]:
                    shaped.update(paused_at=NOW, paused_by="controller", paused_reason="x")
                pending = (event.get("details") or {}).get("pending_human_action")
                shaped["pending_human_action"] = ({
                    "kind": pending, "requested_at": NOW, "reminded_at": None,
                    "escalated_at": None, "counter": None} if isinstance(pending, str) else None)
                with self.subTest(contribution=cid_file, sequence=event["sequence"], kind=event["kind"]):
                    self.check(status_ledger.render(event, shaped, "https://github.com/run"))
                    seen += 1
        self.assertGreater(seen, 10)

    def test_a_pending_action_names_the_exact_command(self):
        for pending, (what, action) in status_ledger.PENDING_ENTRIES.items():
            with self.subTest(pending=pending):
                self.assertTrue(what.endswith("."))
                self.assertNotIn("_", what)
                self.assertTrue(any(verb for _text, verb in action.choices))
        record = contribution(phase="planning", activity="waiting_human", revision=9,
                              pending_human_action={
                                  "kind": "planning_failed", "requested_at": NOW, "reminded_at": None,
                                  "escalated_at": None, "counter": None})
        event = table_event("exhaust_failed_tasks", "planning.idle",
                            "planning.waiting_human")
        body = status_ledger.render(event, record, "https://github.com/run")
        self.assertIn("**Your action:** Read the failed `Planner` runs and fix the cause.\n\n"
                      "* Then, to continue, post:\n\n"
                      '  ```text\n  /upstreaming resume revision=9 reason="..."\n  ```\n\n'
                      "* Or, to stop, post:\n\n"
                      '  ```text\n  /upstreaming park revision=9 reason="..."\n  ```', body)

    def test_every_command_of_an_action_is_a_code_block_of_its_own(self):
        record = contribution(phase="development", activity="waiting_human", revision=3)
        actions = [a for _what, a in status_ledger.PENDING_ENTRIES.values()]
        actions += [a for _what, a in status_ledger.PAUSE_ENTRIES.values()]
        for action in actions:
            with self.subTest(action=action):
                text = status_ledger._fill(action, record)
                outside = re.sub(r"```text\n.*?```", "", text, flags=re.S)
                self.assertNotIn("/upstreaming", outside)
                verbs = [v for _t, v in getattr(action, "choices", ()) if v]
                self.assertEqual(text.count("```text\n"), len(verbs))
                for verb in verbs:
                    command = verb.split("-")[0] if verb.startswith("resume-") else verb
                    self.assertRegex(text, rf"```text\n *{re.escape('/upstreaming ' + command)} "
                                           r"revision=3 ")

    def test_a_reminder_says_so_and_asks_the_same(self):
        record = awaiting_submission(revision=6)
        event = table_event("record_reminder", "handoff.awaiting_submission",
                            "handoff.awaiting_submission")
        event["details"].update(pending_human_action="submit_upstream",
                                bound_to={"head": SHA_A, "revision": 6})
        shown = self.check(status_ledger.render(event, record, "https://github.com/run"))
        self.assertTrue(shown.startswith("Reminder: CI passed, so this contribution can go upstream."))
        self.assertIn(f"/upstreaming submit-upstream revision=6 head={SHA_A}", shown)

    def released(self, **details):
        record = contribution(phase="released", activity="idle", revision=2)
        event = table_event("verify_release", "release_wait.idle", "released.idle")
        event["details"].update(details)
        body = status_ledger.render(event, record, "https://github.com/run")
        return self.check(body), body

    def test_a_pypi_release_is_linked_to_the_page_of_its_version(self):
        link = "[`arc4 0.6.1`](https://pypi.org/project/arc4/0.6.1/)"
        for channel in ({"channel": "pypi_riscv64_wheel"}, {}):   # a target contract names none
            shown, body = self.released(releases={"arc4": "0.6.1"}, **channel)
            self.assertTrue(shown.startswith(f"The riscv64 release is out: {link}.\n"), shown)
            self.assertIn(f"Releases: {link}.", body)
        shown, _ = self.released(releases={"b": "2.0", "a": "1.0"})
        self.assertIn("out: [`a 1.0`](https://pypi.org/project/a/1.0/), "
                      "[`b 2.0`](https://pypi.org/project/b/2.0/).", shown)

    def test_a_github_release_is_linked_to_its_recorded_page(self):
        url = "https://github.com/example/proj/releases/tag/v1.1.0"
        shown, _ = self.released(channel="github_release", releases={"example/proj": "v1.1.0"},
                                 release_url=url)
        self.assertTrue(shown.startswith(
            f"The riscv64 release is out: [`example/proj v1.1.0`]({url})."), shown)

    def test_a_release_without_a_valid_address_is_named_unlinked(self):
        shown, _ = self.released(channel="github_release", releases={"example/proj": "v1.1.0"},
                                 release_url=None)
        self.assertTrue(shown.startswith("The riscv64 release is out: `example/proj v1.1.0`."), shown)
        shown, body = self.released(releases={"a](http://evil.example)": "1.0"})
        self.assertNotIn("](http://evil", shown.replace("`a](http://evil.example) 1.0`", ""))
        self.assertNotIn("pypi.org", body)
        shown, _ = self.released()
        self.assertTrue(shown.startswith("The riscv64 release is out.\n"), shown)

    def test_the_parked_reason_is_one_whole_readable_line(self):
        record = contribution(phase="parked", activity="idle", revision=2,
                              parked_reason="@everyone <!-- x --> [l](http://evil.example) "
                              + "long " * 80 + "ghp_" + "a1B2" * 9)
        event = table_event("park_planning", "planning.agent_running", "parked.idle")
        body = status_ledger.render(event, record, "https://github.com/run")
        shown = body.split("<details>")[0]
        reason = next(line for line in shown.splitlines() if line.startswith("- Reason: "))
        self.assertTrue(reason.startswith("- Reason: [`@everyone`](https://github.com/everyone) x l long"), reason)
        self.assertNotIn("evil.example", body)
        self.assertIn("long " * 79 + "long", reason)
        self.assertNotIn("\u2026", reason)
        self.assertNotIn("ghp_", body)
        self.assertEqual(body.count("<!--"), 1)
        self.assertEqual(body.count("@everyone"), 1)
        self.assertIn("`@everyone`", reason)   # in a code span: it notifies no one

    def test_a_stop_states_why_from_what_the_pipeline_recorded(self):
        record = contribution(phase="upstream_review", activity="waiting_human", revision=4,
                              pending_human_action={
                                  "kind": "answer_reviewer", "requested_at": NOW, "reminded_at": None,
                                  "escalated_at": None, "counter": None})
        event = table_event("require_reviewer_answer", "upstream_review.agent_running",
                            "upstream_review.waiting_human")
        event["details"].update(result_status="no_change", reason=(
            "No change: the only CI failure is the job 'Test Templates (debian)' (job 1, step "
            "'Run tests'); the others passed.\n\nCause: debian:11 (bullseye) is end of life. More."))
        shown = self.check(status_ledger.render(event, record, "https://github.com/run"))
        self.assertTrue(shown.startswith("CI fails on the upstream PR, and the agent made no change."))
        self.assertIn("- CI fails in `Test Templates (debian)`: debian:11 (bullseye) is end of life.",
                      shown)
        event["details"].update(result_status="no_change", reason="No change: nothing to do.")
        shown = status_ledger.render(event, record, "https://github.com/run").split("<details>")[0]
        self.assertTrue(shown.startswith("The agent made no change to the upstream PR."))
        self.assertIn("- Why: nothing to do.", shown)
        # A budget that ran out, and a run that never started.
        parked = contribution(phase="parked", activity="idle", revision=4)
        event = table_event("exhaust_failed_tasks", "development.fix_needed", "parked.idle")
        event["details"]["exhausted"] = ["failed_tasks"]
        shown = self.check(status_ledger.render(event, parked, "https://github.com/run"))
        self.assertIn("- Used up: tries in a row that did not succeed.", shown)
        waiting = contribution(activity="waiting_human", revision=5, pending_human_action={
            "kind": "task_failed", "requested_at": NOW, "reminded_at": None,
            "escalated_at": None, "counter": "failed_tasks"})
        event = table_event("exhaust_failed_tasks", "development.agent_running",
                            "development.waiting_human")
        event["details"].update(count=3, limit=3, result="unstarted", why="the payload is " + "x" * 400)
        shown = self.check(status_ledger.render(event, waiting, "https://github.com/run"))
        self.assertTrue(shown.startswith("The run of the task did not start."), shown)
        # The recorded reason is shown whole.
        self.assertIn("- Why: the payload is " + "x" * 400 + ".", shown)
        self.assertNotIn("\u2026", shown)
