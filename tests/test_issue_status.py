# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The status and labels of a tracking issue follow the lifecycle; a closed
tracking issue of a live contribution is read like an open one."""
from __future__ import annotations

import copy
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from pipeline import collect, engine, intake, issue_links, issue_status, lifecycle
from pipeline import tick as tick_module
from pipeline.common import ABANDONED_LABEL, INTAKE_LABEL, PARKED_LABEL
from pipeline.steps import decide as controller
from scripts import audit_repository_settings
from tests.helpers import NOW, OWNER, awaiting_submission, comment, contribution, policy

POLICY = policy()
ROOT = Path(__file__).parents[1]
CATEGORY = issue_status.CATEGORIES
# The issue status and the project status of each phase, in every activity.
PHASES = {
    "queued": ("Todo", "Todo"),
    "planning": ("In progress", "In Development"), "development": ("In progress", "In Development"),
    "handoff": ("In review", "In Review"), "upstream_review": ("In review", "In Review"),
    "upstream_tracking": ("In review", "In Review"),
    "release_wait": ("Done", "Done"), "released": ("Done", "Done"),
    "parked": ("Not planned", "Parked"), "closed": ("Not planned", None),
}
EXPECTED = {key: PHASES[key.split(".")[0]][0] for key in lifecycle.LIFECYCLE}
# The states whose project status is not the one of their phase.
BOARD_OVERRIDES = {
    "queued.waiting_human": "Waiting for Human", "planning.waiting_human": "Waiting for Human",
    "development.waiting_human": "Waiting for Human", "handoff.waiting_human": "Waiting for Human",
    "upstream_review.waiting_human": "Waiting for Human",
    "upstream_tracking.waiting_human": "Waiting for Human",
    "handoff.awaiting_submission": "Ready to Submit",
    "handoff.preparing": "In Development",
    "handoff.waiting_upstream_pr": "Waiting for Submission",
}


def issue_object(number, status="Backlog", labels=(INTAKE_LABEL,), state="open",
                 body="### Upstream repository\n\nhttps://github.com/example/proj\n"):
    category = {"Backlog": "backlog", "Todo": "planned", "In progress": "started",
                "In review": "started", "Done": "completed", "Not planned": "not_planned"}[status]
    return {"id": 1000 + number, "number": number, "state": state, "body": body,
            "labels": [{"name": name} for name in labels],
            "status": {"id": 1, "name": status, "category": category}}


class FakeGitHub:
    """The issues of the control repository, with the status behavior of the
    preview: setting Done or Not planned closes the issue, an open status
    reopens it."""

    def __init__(self, issues, *, preview=True, fail_patch=(), list_status=True, board=None,
                 fail_body=(), store_body=None, edit_after_list=None):
        self.issues = {i["number"]: copy.deepcopy(i) for i in issues}
        # A body GitHub stores instead of the one written, and a description
        # a human writes between the listing and the next read.
        self.fail_body, self.store_body = set(fail_body), store_body
        self.edit_after_list = edit_after_list
        self.preview, self.fail_patch, self.list_status = preview, set(fail_patch), list_status
        self.calls = []
        # The items of the project by issue number: their status name. An
        # issue without an item is not on the project.
        self.board = dict(board or {})
        self.board_calls = []

    def board_writes(self):
        return [c for c in self.board_calls if c[0] in ("add", "set")]

    def graphql(self, query, variables):
        if query is issue_status.BOARD_QUERY:
            self.board_calls.append(("read", None))
            options = [{"id": f"opt-{n}", "name": n}
                       for n in ("Todo", "In Development", "In Review", "Done", "Waiting for Human",
                                 "Ready to Submit", "Waiting for Submission", "Parked")]
            return {"organization": {"projectV2": {
                "id": "project", "field": {"id": "field", "options": options}}}}
        if query is issue_status.BOARD_ITEM_QUERY:
            number = variables["number"]
            self.board_calls.append(("item", number))
            if number not in self.issues:
                raise issue_status.StatusError("GraphQL failed: not found", not_found=True)

            def node(ident, project, owner, status):
                return {"id": ident, "project": {"number": project, "owner": {"login": owner}},
                        "fieldValueByName": {"name": status} if status else None}
            # The issue is on other projects too, one with the same number.
            nodes = [node("item-other", 7, "riseproject-dev", "Done"),
                     node("item-user", issue_status.BOARD_NUMBER, "someone", "Done")]
            if number in self.board:
                nodes.append(node(f"item-{number}", issue_status.BOARD_NUMBER,
                                  issue_status.BOARD_OWNER, self.board[number]))
            return {"repository": {"issue": {"id": f"issue-{number}",
                                             "projectItems": {"nodes": nodes}}}}
        if query is issue_status.BOARD_ADD:
            number = int(variables["content"].split("-")[1])
            self.board_calls.append(("add", number))
            self.board.setdefault(number, None)
            return {"addProjectV2ItemById": {"item": {"id": f"item-{number}"}}}
        if query is issue_status.BOARD_SET:
            number = int(variables["item"].split("-")[1])
            name = variables["option"].removeprefix("opt-")
            self.board_calls.append(("set", number, name))
            self.board[number] = name
            return {"updateProjectV2ItemFieldValue": {"projectV2Item": {"id": variables["item"]}}}
        raise AssertionError(query)

    def writes(self):
        """The status and label writes; the description writes are in
        ``body_writes``."""
        return [c for c in self.calls if c[0] != "GET" and "body" not in (c[2] or {})]

    def body_writes(self):
        return [c[2]["body"] for c in self.calls if c[0] == "PATCH" and "body" in (c[2] or {})]

    def request(self, method, path, body=None):
        self.calls.append((method, path, body))
        if path.endswith("/planning-statuses"):
            if not self.preview:
                raise issue_status.StatusError("HTTP 404", 404)
            return [{"id": i, "name": n, "category": CATEGORY[n]} for i, n in enumerate(CATEGORY)]
        if "/issues?" in path:
            items = copy.deepcopy(list(self.issues.values())) if "page=1" in path else []
            if not self.list_status:
                for item in items:
                    item.pop("status", None)
            for number_, text in (self.edit_after_list or {}).items():
                self.issues[number_]["body"] = text
            return items
        number = int(path.split("/issues/")[1].split("/")[0])
        if number not in self.issues:
            raise issue_status.StatusError("HTTP 404", 404)
        issue = self.issues[number]
        if method == "GET":
            return copy.deepcopy(issue)
        if path.endswith("/labels") and method == "POST":
            issue["labels"] += [{"name": n} for n in body["labels"]]
            return issue["labels"]
        if "/labels/" in path and method == "DELETE":
            issue["labels"] = [x for x in issue["labels"] if x["name"] != path.rsplit("/", 1)[1]]
            return issue["labels"]
        if method == "PATCH" and "body" in body:
            if number in self.fail_body:
                raise issue_status.StatusError("HTTP 500", 500)
            issue["body"] = body["body"] if self.store_body is None else self.store_body
            return copy.deepcopy(issue)
        if method == "PATCH":
            if number in self.fail_patch:
                raise issue_status.StatusError("HTTP 500", 500)
            if not self.preview:
                return {k: v for k, v in issue.items() if k != "status"}
            name = body["status"]
            issue["status"] = {"id": 1, "name": name, "category": CATEGORY[name]}
            issue["state"] = "closed" if CATEGORY[name] in ("completed", "not_planned") else "open"
            return copy.deepcopy(issue)
        raise AssertionError((method, path))


def write_records(root: Path, *records):
    directory = root / ".state/contributions"
    directory.mkdir(parents=True)
    for record in records:
        (directory / (record["contribution_id"].replace("/", "--") + ".json")).write_text(
            json.dumps(record))


def run(records, github, **kwargs):
    warnings = []
    with tempfile.TemporaryDirectory() as tmp:
        write_records(Path(tmp), *records)
        receipts = issue_status.project(Path(tmp), github, emit=warnings.append)
    return receipts, warnings


def rec(phase, activity, number=12, **over):
    record = contribution(phase=phase, activity=activity, **over)
    record["tracking_issue"] = dict(record["tracking_issue"], number=number)
    record["contribution_id"] = f"example--proj/{number}"
    return record


class TestMapping(unittest.TestCase):
    def test_every_state_of_the_table_has_its_status(self):
        self.assertEqual(set(issue_status.STATE_STATUS), set(lifecycle.LIFECYCLE))
        self.assertEqual(issue_status.STATE_STATUS, EXPECTED)

    def test_the_status_follows_the_phase_in_a_human_wait_and_while_paused(self):
        for key in lifecycle.LIFECYCLE:
            phase, activity = key.split(".")
            record = rec(phase, activity, paused=True)
            self.assertEqual(issue_status.desired(record)[0], PHASES[phase][0], key)

    def test_labels_follow_the_phase(self):
        for key in lifecycle.LIFECYCLE:
            expected = {"parked.idle": {PARKED_LABEL}, "closed.idle": {ABANDONED_LABEL}}.get(key, set())
            self.assertEqual(issue_status.labels_of_state(key), expected, key)

    def test_a_status_matches_by_category_and_by_name_only_within_started(self):
        started = {"name": "In review", "category": "started"}
        self.assertTrue(issue_status.matches(started, "In review"))
        self.assertFalse(issue_status.matches(started, "In progress"))
        self.assertTrue(issue_status.matches({"name": "Ready", "category": "planned"}, "Todo"))
        self.assertFalse(issue_status.matches({"name": "Duplicate", "category": "duplicate"}, "Not planned"))
        self.assertFalse(issue_status.matches(None, "Todo"))


class TestProjection(unittest.TestCase):
    def test_the_first_tick_sets_todo_and_a_second_one_writes_nothing(self):
        github = FakeGitHub([issue_object(12)])
        receipts, warnings = run([rec("queued", "idle")], github)
        self.assertEqual(github.writes(), [("PATCH", "/repos/riseproject-dev/porting-agent/issues/12",
                                            {"status": "Todo"})])
        self.assertEqual((receipts[0]["result"], warnings), ("status_set", []))
        github.calls.clear()
        receipts, _ = run([rec("queued", "idle")], github)
        self.assertEqual((github.writes(), receipts[0]["result"]), ([], "unchanged"))

    def test_the_live_contribution_in_upstream_review_gets_in_review(self):
        github = FakeGitHub([issue_object(1, "In progress")])
        run([rec("upstream_review", "waiting_ci_or_review", number=1)], github)
        self.assertEqual([c[2] for c in github.writes()], [{"status": "In review"}])

    def test_drift_is_corrected_on_every_tick(self):
        github = FakeGitHub([issue_object(12, "In progress")])
        # GitHub moved the status itself, for a linked pull request.
        github.issues[12]["status"] = {"id": 3, "name": "In review", "category": "started"}
        run([rec("development", "waiting_ci")], github)
        self.assertEqual(github.issues[12]["status"]["name"], "In progress")

    def test_a_wait_and_a_paused_contribution_get_the_status_of_their_phase(self):
        for record in (rec("release_wait", "waiting_human"), rec("released", "idle")):
            github = FakeGitHub([issue_object(12, "Done", state="closed")])
            run([record], github)
            self.assertEqual(github.writes(), [])
        github = FakeGitHub([issue_object(12, "In review")])
        run([rec("development", "waiting_human")], github)
        self.assertEqual([c[2] for c in github.writes()], [{"status": "In progress"}])
        # A closed issue of a phase in progress is reopened, paused or not.
        github = FakeGitHub([issue_object(12, "Not planned", state="closed")])
        run([rec("development", "waiting_ci", paused=True)], github)
        self.assertEqual(github.issues[12]["state"], "open")
        self.assertEqual(github.issues[12]["status"]["name"], "In progress")

    def test_done_closes_the_issue_and_the_next_tick_leaves_it_closed(self):
        github = FakeGitHub([issue_object(12, "In review")])
        run([rec("release_wait", "idle")], github)
        self.assertEqual((github.issues[12]["status"]["name"], github.issues[12]["state"]),
                         ("Done", "closed"))
        github.calls.clear()
        run([rec("release_wait", "idle")], github)
        self.assertEqual(github.writes(), [])

    def test_park_adds_its_label_and_a_refresh_removes_it_and_reopens(self):
        github = FakeGitHub([issue_object(12, "In progress")])
        run([rec("parked", "idle")], github)
        issue = github.issues[12]
        self.assertEqual(sorted(x["name"] for x in issue["labels"]), sorted([INTAKE_LABEL, PARKED_LABEL]))
        self.assertEqual((issue["status"]["name"], issue["state"]), ("Not planned", "closed"))
        github.calls.clear()
        # The refresh restarts the contribution in planning.
        run([rec("planning", "idle")], github)
        self.assertEqual([x["name"] for x in issue["labels"]], [INTAKE_LABEL])
        self.assertEqual((issue["status"]["name"], issue["state"]), ("In progress", "open"))

    def test_a_closed_contribution_is_abandoned_and_a_resume_from_it_removes_the_label(self):
        github = FakeGitHub([issue_object(12, "In progress")])
        run([rec("closed", "idle")], github)
        issue = github.issues[12]
        self.assertEqual(sorted(x["name"] for x in issue["labels"]), sorted([ABANDONED_LABEL, INTAKE_LABEL]))
        self.assertEqual(issue["status"]["name"], "Not planned")
        run([rec("parked", "idle")], github)
        self.assertEqual(sorted(x["name"] for x in issue["labels"]), sorted([INTAKE_LABEL, PARKED_LABEL]))
        run([rec("development", "waiting_ci")], github)
        self.assertEqual([x["name"] for x in issue["labels"]], [INTAKE_LABEL])
        self.assertEqual(issue["status"]["name"], "In progress")

    def test_labels_are_set_for_a_paused_parked_contribution(self):
        github = FakeGitHub([issue_object(12, "In progress")])
        run([rec("parked", "idle", paused=True)], github)
        self.assertEqual(github.issues[12]["status"]["name"], "Not planned")
        self.assertIn(PARKED_LABEL, [x["name"] for x in github.issues[12]["labels"]])

    def test_the_preview_being_unavailable_skips_statuses_once_and_keeps_labels(self):
        github = FakeGitHub([issue_object(12), issue_object(13)], preview=False)
        receipts, warnings = run([rec("parked", "idle"), rec("development", "waiting_ci", number=13)],
                                 github)
        self.assertEqual(len(warnings), 1)
        self.assertIn("not in the issue status preview", warnings[0])
        self.assertTrue(warnings[0].startswith("::warning "))
        self.assertFalse([c for c in github.writes() if c[0] == "PATCH"])
        self.assertIn(PARKED_LABEL, [x["name"] for x in github.issues[12]["labels"]])

    def test_an_ignored_status_field_stops_the_status_writes_with_one_warning(self):
        github = FakeGitHub([issue_object(12), issue_object(13)])
        github.preview = True
        original = github.request

        def ignoring(method, path, body=None):
            result = original(method, path, body)
            if method == "PATCH":
                return {k: v for k, v in result.items() if k != "status"}
            return result
        github.request = ignoring
        receipts, warnings = run([rec("queued", "idle"), rec("queued", "idle", number=13)], github)
        self.assertEqual(len(warnings), 1)
        self.assertEqual(len([c for c in github.writes() if c[0] == "PATCH"]), 1)

    def test_a_failed_write_is_a_warning_and_the_others_go_on(self):
        github = FakeGitHub([issue_object(12), issue_object(13)], fail_patch={12})
        receipts, warnings = run([rec("queued", "idle"), rec("queued", "idle", number=13)], github)
        self.assertEqual([r["result"] for r in receipts], ["failed", "status_set"])
        self.assertEqual(len(warnings), 1)
        self.assertIn("#12", warnings[0])
        # Retried by the next tick.
        github.fail_patch.clear()
        run([rec("queued", "idle"), rec("queued", "idle", number=13)], github)
        self.assertEqual(github.issues[12]["status"]["name"], "Todo")

    def test_an_issue_the_listing_shows_without_a_status_is_read_directly(self):
        github = FakeGitHub([issue_object(12)], list_status=False)
        run([rec("queued", "idle")], github)
        self.assertIn(("GET", "/repos/riseproject-dev/porting-agent/issues/12", None), github.calls)
        self.assertEqual(github.issues[12]["status"]["name"], "Todo")

    def test_an_unlisted_issue_is_read_directly_and_the_reads_are_bounded(self):
        github = FakeGitHub([issue_object(n) for n in range(100, 140)])
        github.request_list = github.request
        listing = github.request

        def empty_list(method, path, body=None):
            if "/issues?" in path:
                github.calls.append((method, path, body))
                return []
            return listing(method, path, body)
        github.request = empty_list
        receipts, _ = run([rec("queued", "idle", number=n) for n in range(100, 140)], github)
        results = [r["result"] for r in receipts]
        self.assertEqual(results.count("deferred"), 40 - issue_status.DIRECT_READS)
        self.assertEqual(results.count("status_set"), issue_status.DIRECT_READS)

    def test_the_token_is_required_and_never_replaced(self):
        with self.assertRaises(issue_status.StatusError):
            issue_status.Api("")

    def test_the_client_sends_the_version_the_status_needs(self):
        self.assertEqual(issue_status.API_VERSION, "2026-03-10")

    def test_one_record_per_tracking_issue_the_live_one(self):
        old = rec("closed", "idle")
        old.update(contribution_id="example--proj/12b", created_at="2026-01-01T00:00:00+00:00")
        new = rec("development", "waiting_ci", created_at="2026-02-01T00:00:00+00:00")
        github = FakeGitHub([issue_object(12)])
        receipts, _ = run([old, new], github)
        self.assertEqual([r["contribution"] for r in receipts], ["example--proj/12"])
        self.assertEqual(github.issues[12]["status"]["name"], "In progress")


class TestProjectBoard(unittest.TestCase):
    """The `Status` field of the item in the project "Porting Agent" is the
    issue status, under the project's name."""

    def test_every_state_of_the_table_has_its_project_status(self):
        self.assertEqual(set(issue_status.BOARD_STATE_STATUS), set(lifecycle.LIFECYCLE))
        self.assertLessEqual(set(BOARD_OVERRIDES), set(lifecycle.LIFECYCLE))
        self.assertEqual(issue_status.BOARD_STATE_NAMES, BOARD_OVERRIDES)
        for key, status in issue_status.BOARD_STATE_STATUS.items():
            if key in BOARD_OVERRIDES:
                self.assertEqual(status, BOARD_OVERRIDES[key], key)
                continue
            phase = key.split(".")[0]
            self.assertEqual(status, PHASES[phase][1], key)
            self.assertEqual(status, issue_status.BOARD_PHASE_NAMES.get(
                phase, issue_status.BOARD_NAMES[issue_status.STATE_STATUS[key]]), key)

    def test_a_human_wait_is_waiting_for_human_and_its_issue_follows_the_phase(self):
        github = FakeGitHub([issue_object(12, "In progress")], board={12: "In Development"})
        receipts, _ = run([rec("development", "waiting_human", paused=True)], github)
        self.assertEqual(github.board[12], "Waiting for Human")
        self.assertEqual(github.writes(), [])
        self.assertEqual(receipts[0]["board_result"], "status_set")
        # The resume moves it back to the status of the phase.
        run([rec("development", "fix_needed")], github)
        self.assertEqual(github.board[12], "In Development")

    def test_the_submission_gate_is_ready_to_submit(self):
        github = FakeGitHub([issue_object(12, "In review")], board={12: "In Development"})
        run([rec("handoff", "awaiting_submission")], github)
        self.assertEqual(github.board[12], "Ready to Submit")
        self.assertEqual(github.writes(), [])

    def test_the_preparation_of_the_submission_is_in_development(self):
        github = FakeGitHub([issue_object(12, "In review")], board={12: "Ready to Submit"})
        run([rec("handoff", "preparing")], github)
        self.assertEqual(github.board[12], "In Development")
        self.assertEqual(github.writes(), [])

    def test_a_posted_package_is_waiting_for_submission(self):
        github = FakeGitHub([issue_object(12, "In review")], board={12: "Ready to Submit"})
        run([rec("handoff", "waiting_upstream_pr")], github)
        self.assertEqual(github.board[12], "Waiting for Submission")
        self.assertEqual(github.writes(), [])

    def test_the_waits_not_chosen_and_a_pause_follow_the_phase(self):
        for phase, activity, status in (("release_wait", "waiting_human", "Done"),
                                        ("development", "waiting_ci", "In Development")):
            github = FakeGitHub([issue_object(12)], board={12: "Todo"})
            run([rec(phase, activity, paused=True)], github)
            self.assertEqual(github.board[12], status, (phase, activity))

    def test_the_status_is_set_once_and_drift_is_set_back(self):
        github = FakeGitHub([issue_object(12, "In review")], board={12: "In Development"})
        receipts, warnings = run([rec("upstream_review", "waiting_ci_or_review")], github)
        self.assertEqual(github.board_writes(), [("set", 12, "In Review")])
        self.assertEqual((receipts[0]["board_result"], warnings), ("status_set", []))
        github.board_calls.clear()
        receipts, _ = run([rec("upstream_review", "waiting_ci_or_review")], github)
        self.assertEqual((github.board_writes(), receipts[0]["board_result"]), ([], "unchanged"))
        github.board[12] = "Done"
        run([rec("upstream_review", "waiting_ci_or_review")], github)
        self.assertEqual(github.board[12], "In Review")

    def test_an_issue_not_on_the_project_is_added_with_its_status(self):
        github = FakeGitHub([issue_object(12)])
        receipts, _ = run([rec("queued", "idle")], github)
        self.assertEqual(github.board_writes(), [("add", 12), ("set", 12, "Todo")])
        self.assertTrue(receipts[0]["board_added"])

    def test_released_is_done_parked_is_parked_and_closed_keeps_the_status(self):
        github = FakeGitHub([issue_object(12, "Done", state="closed")], board={12: "In Review"})
        run([rec("released", "idle")], github)
        self.assertEqual(github.board[12], "Done")
        for paused in (False, True):
            github = FakeGitHub([issue_object(12, "In progress")], board={12: "In Development"})
            receipts, _ = run([rec("parked", "idle", paused=paused)], github)
            self.assertEqual((github.board[12], receipts[0]["board_result"]), ("Parked", "status_set"))
        github = FakeGitHub([issue_object(12, "In progress")], board={12: "In Development"})
        receipts, _ = run([rec("closed", "idle")], github)
        self.assertEqual((github.board_writes(), receipts[0]["board_result"]), ([], "kept"))
        # A kept status never adds the issue to the project.
        github = FakeGitHub([issue_object(12)])
        run([rec("closed", "idle")], github)
        self.assertEqual(github.board_writes(), [])

    def test_a_deleted_issue_is_not_added(self):
        github = FakeGitHub([])
        receipts, _ = run([rec("development", "waiting_ci")], github)
        self.assertEqual(github.board_writes(), [])
        self.assertEqual(receipts[0]["board_result"], "issue_deleted")

    def test_an_unreadable_project_is_one_warning_and_the_issue_status_is_still_set(self):
        github = FakeGitHub([issue_object(12)])

        def failing(query, variables):
            raise issue_status.StatusError("GraphQL failed: Resource not accessible by integration")
        github.graphql = failing
        receipts, warnings = run([rec("queued", "idle")], github)
        self.assertEqual((receipts[0]["result"], receipts[0]["board_result"]), ("status_set", "unread"))
        self.assertEqual(len(warnings), 1)
        self.assertIn("the project could not be read", warnings[0])

    def test_what_the_caller_read_is_not_read_again(self):
        github = FakeGitHub([issue_object(12, "Todo")], board={12: "Done"})
        repository = issue_status.read_repository(github)
        item = issue_status.read_board_item(github, 12)
        self.assertEqual(item, {"issue_id": "issue-12", "id": "item-12", "status": "Done"})
        github.board_calls.clear()
        issue_status.project(Path("."), github, emit=self.fail, records=[rec("queued", "idle")],
                             repository=repository, listed={12: github.issues[12]},
                             items={12: item})
        self.assertEqual(github.board_calls, [("set", 12, "Todo")])

    def test_an_item_that_could_not_be_read_is_left_alone(self):
        github = FakeGitHub([issue_object(12, "Todo")], board={12: "Done"})
        warnings = []
        [receipt] = issue_status.project(
            Path("."), github, emit=warnings.append, records=[rec("queued", "idle")],
            items={12: issue_status.StatusError("HTTP 502", 502)})
        self.assertEqual((receipt["board_result"], github.board_writes()), ("failed", []))
        self.assertEqual(len(warnings), 1)


class TestClosedTrackingIssues(unittest.TestCase):
    """Done and Not planned close the issue; the contribution lives on."""

    def tick(self, record, comments=(), issues=(), tracking=None):
        number = record["tracking_issue"]["number"]
        closed = dict(issue_object(number, "Not planned", state="closed"),
                      body=record["tracking_issue"]["description"])
        return controller.tick(
            contributions={"c": copy.deepcopy(record)}, consumed={}, policy=POLICY, inputs=controller.Inputs(
                now=datetime.fromisoformat(NOW), issues=list(issues), comments=list(comments),
                tracking_issues={number: closed} if tracking is None else tracking))

    def command(self, record, text):
        return [{"issue_number": record["tracking_issue"]["number"],
                 "comment": comment(text, OWNER, cid=77)}]

    def test_refresh_on_the_closed_issue_of_a_parked_contribution_applies(self):
        record = contribution(phase="parked", activity="idle", parked_reason="No patch", revision=3)
        result = self.tick(record, self.command(
            record, f'/upstreaming refresh revision={record["revision"]} reason="again"'))
        decision = [d for d in result.report["commands"]]
        self.assertTrue(decision, result.report)
        self.assertNotIn("rejected", json.dumps(decision), decision)
        self.assertTrue([e for k, e in result.staged if k == "events"])
        moved = [r for k, r in result.staged if k == "contributions"][-1]
        self.assertNotEqual(engine.state_key(moved), "parked.idle")

    def test_submit_upstream_on_the_closed_issue_of_a_gate_applies(self):
        record = awaiting_submission(last_ci_evidence_id=None)
        text = (f"/upstreaming submit-upstream revision={record['revision']} "
                f"head={record['fork']['head_sha']}")
        number = record["tracking_issue"]["number"]
        output = tick_module.tick(
            None, tick_module.Snapshot({"c": copy.deepcopy(record)}, {}, {}),
            policy=POLICY, now=datetime.fromisoformat(NOW), publications=[],
            observe=False, task_runs=[], 
            comments=self.command(record, text),
            tracking_issues={number: issue_object(number, "Not planned", state="closed")})
        self.assertEqual([c["result"] for c in output.report["controller"]["commands"]], ["accepted"])
        self.assertEqual([e["kind"] for k, e in output.staged if k == "events"][0], "submit_upstream")

    def test_resume_on_the_closed_issue_of_a_paused_contribution_applies(self):
        record = contribution(phase="development", activity="fix_needed", paused=True,
                              paused_at=NOW, paused_by="human", paused_reason="hold")
        result = self.tick(record, self.command(
            record, f'/upstreaming resume revision={record["revision"]} reason="go"'))
        self.assertEqual([e["kind"] for k, e in result.staged if k == "events"][:1], ["resume_pause"])

    def test_a_closed_tracking_issue_is_not_a_withdrawal(self):
        # Closing the issue leaves the intake label; only removing the label withdraws.
        record = contribution(phase="queued", activity="idle")
        result = self.tick(record)
        self.assertNotIn("withdraw_request", [e["kind"] for k, e in result.staged if k == "events"])
        self.assertFalse([d for d in result.report["intake"] if d["decision"] == "cancelled"])

    def test_intake_never_admits_a_closed_issue_as_new_and_skips_a_known_one(self):
        record = contribution(phase="release_wait", activity="idle")
        known = dict(issue_object(record["tracking_issue"]["number"], "Done", state="closed"),
                     body="x", user={"id": OWNER["id"]})
        stranger = dict(issue_object(99, "Not planned", state="closed"),
                        body=record["tracking_issue"]["description"], user={"id": OWNER["id"]})
        known["id"] = record["tracking_issue"]["id"]
        result = self.tick(record, issues=[known, stranger])
        decisions = {d["issue"]: d["decision"] for d in result.report["intake"]}
        self.assertEqual(decisions, {99: "closed"})
        self.assertEqual([k for k, _ in result.staged], [])

    def test_the_collector_reads_the_comments_of_every_tracking_issue(self):
        class Recording:
            def __init__(self):
                self.paths = []

            def paginate_all(self, path, **kwargs):
                if kwargs.get("report") is not None:
                    kwargs["report"]["pages"] = 1
                return self.paginate(path)

            def paginate(self, path, **kwargs):
                self.paths.append(path)
                if "/comments" in path:
                    return [{"id": 5, "body": "/upstreaming resume revision=1", "user": {
                        "id": 1, "login": "o"}}]
                return []

        api = Recording()
        found = collect.command_comments(api, [12], None)
        self.assertEqual([c["issue_number"] for c in found], [12])

    def test_the_command_reaches_a_record_whose_issue_is_not_listed_as_live(self):
        # A released or closed contribution is not fetched again (`tracking_issues`),
        # yet its issue's comments are still collected for a command.
        class Api:
            def get(self, path):
                raise AssertionError(path)

        records = [contribution(phase="closed", activity="idle")]
        self.assertEqual(collect.tracking_issues(Api(), records, []), {})


class TestLinksFooter(unittest.TestCase):
    DEV = "https://github.com/riseproject-upstreaming/proj/pull/1"
    UP = "https://github.com/example/proj/pull/675"
    TEXT = "### Upstream repository\n\nhttps://github.com/example/proj\n"

    def upstream(self, **over):
        return rec("upstream_review", "waiting_ci_or_review", upstream_pr={
            "number": 675, "url": self.UP, "head_sha": "c" * 40, "base_ref": "main"}, **over)

    def test_the_footer_names_the_development_pr_and_keeps_the_description(self):
        github = FakeGitHub([issue_object(12, "In progress")])
        receipts, warnings = run([rec("development", "waiting_ci")], github)
        [body] = github.body_writes()
        self.assertTrue(body.startswith(self.TEXT + issue_links.SEPARATOR + issue_links.START))
        self.assertIn(f"- Development PR: {self.DEV}", body)
        self.assertNotIn("Upstream PR", body)
        self.assertTrue(body.endswith(issue_links.END))
        self.assertEqual(issue_links.strip(body), self.TEXT)
        self.assertEqual((receipts[0]["links"], warnings), ("set", []))
        github.calls.clear()
        receipts, _ = run([rec("development", "waiting_ci")], github)
        self.assertEqual((github.body_writes(), receipts[0]["links"]), ([], "unchanged"))

    def test_the_upstream_pr_is_added_to_the_footer_in_place(self):
        github = FakeGitHub([issue_object(12, "In progress")])
        run([rec("development", "waiting_ci")], github)
        # A human appends a note after the footer.
        github.issues[12]["body"] += "\n\nThanks!"
        github.calls.clear()
        run([self.upstream()], github)
        [body] = github.body_writes()
        self.assertEqual(body.count(issue_links.START), 1)
        self.assertIn(f"- Development PR: {self.DEV}\n- Upstream PR: {self.UP}", body)
        self.assertEqual(issue_links.strip(body), self.TEXT + "\n\nThanks!")

    def test_an_edit_between_the_listing_and_the_write_is_kept(self):
        edited = "A newer description a human wrote.\n"
        github = FakeGitHub([issue_object(12, "In review")], edit_after_list={12: edited})
        run([self.upstream()], github)
        [body] = github.body_writes()
        self.assertEqual(issue_links.strip(body), edited)

    def test_a_record_without_a_pr_writes_no_footer_and_a_broken_footer_is_kept(self):
        github = FakeGitHub([issue_object(12, "Todo")])
        run([rec("queued", "idle", fork=None)], github)
        self.assertEqual(github.body_writes(), [])
        broken = self.TEXT + "\n\n" + issue_links.START + "\nhalf a footer"
        github = FakeGitHub([issue_object(12, "In progress", body=broken)])
        run([rec("development", "waiting_ci")], github)
        [body] = github.body_writes()
        self.assertTrue(body.startswith(broken + issue_links.SEPARATOR + issue_links.START))

    def test_a_failed_footer_write_is_a_warning_and_the_status_is_still_set(self):
        github = FakeGitHub([issue_object(12, "Backlog")], fail_body={12})
        receipts, warnings = run([rec("development", "waiting_ci")], github)
        self.assertEqual((receipts[0]["links"], receipts[0]["result"]), ("failed", "status_set"))
        self.assertEqual(len(warnings), 1)
        self.assertIn("links footer", warnings[0])
        github = FakeGitHub([issue_object(12, "In progress")], store_body="something else")
        receipts, warnings = run([rec("development", "waiting_ci")], github)
        self.assertEqual(receipts[0]["links"], "failed")
        self.assertIn("readback", warnings[0])

    def test_only_well_formed_links_are_rendered(self):
        record = self.upstream()
        record["fork"] = dict(record["fork"], name="evil/../x", pr_number=1)
        record["upstream_pr"] = dict(record["upstream_pr"], number="675)](javascript:")
        self.assertEqual(issue_links.links(record), [])
        self.assertIsNone(issue_links.block(record))

    def test_intake_parses_the_request_without_the_footer(self):
        body = issue_links.with_footer(
            "### Upstream repository\n\nhttps://github.com/example/proj\n\n"
            "### Packages\n\nproj\n\n### Additional notes\n\nA note.", self.upstream())
        issue = {"id": 1012, "number": 12, "title": "[upstreaming] example/proj",
                 "body": body, "user": dict(OWNER)}
        request = intake.parse_request(issue, POLICY)
        self.assertEqual((request.notes, request.body), ("A note.", issue_links.strip(body)))


class TestDeclarations(unittest.TestCase):
    def test_the_pipeline_labels_are_declared_and_agree_with_the_setup_record(self):
        settings = json.loads((ROOT / ".github/repository-settings.json").read_text())
        self.assertEqual(audit_repository_settings.label_problems(settings), [])
        names = [label["name"] for label in settings["labels"]]
        self.assertEqual(names, list(audit_repository_settings.PIPELINE_LABELS))

    def test_the_audit_fails_for_a_missing_or_differing_label(self):
        settings = json.loads((ROOT / ".github/repository-settings.json").read_text())
        settings["labels"] = settings["labels"][:2]
        problems = audit_repository_settings.label_problems(settings)
        self.assertTrue(any("upstreaming-abandoned is not declared" in p for p in problems), problems)
        self.assertTrue(any("upstreaming-abandoned differs" in p for p in problems), problems)
        settings = json.loads((ROOT / ".github/repository-settings.json").read_text())
        settings["labels"][1]["color"] = "000000"
        self.assertTrue(any("upstreaming-parked differs" in p
                            for p in audit_repository_settings.label_problems(settings)))

    def test_the_controller_sets_statuses_with_the_control_token(self):
        """The tick sets them, with the control App token of the job, and a
        failure of the projection never stops the tick."""
        import yaml
        controller_yml = yaml.safe_load((ROOT / ".github/workflows/controller.yml").read_text())
        step = next(s for s in controller_yml["jobs"]["tick"]["steps"]
                    if s.get("name") == "Tick")
        self.assertEqual(step["env"]["GH_TOKEN"],
                         "${{ steps.control-token.outputs.token }}")
        self.assertNotIn("github.token", json.dumps(step))
        self.assertNotIn("secrets.GITHUB_TOKEN", json.dumps(step))
        source = (ROOT / "pipeline/steps/projections.py").read_text()
        self.assertIn('"issue_status", lambda: issue_status.project(', source)

if __name__ == "__main__":
    unittest.main()
