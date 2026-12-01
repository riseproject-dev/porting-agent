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

import collect
import controller
import engine
import issue_status
import lifecycle
import reconcile
from common import ABANDONED_LABEL, INTAKE_LABEL, PARKED_LABEL
from scripts import audit_repository_settings
from tests.helpers import NOW, OWNER, awaiting_submission, comment, contribution, policy

POLICY = policy()
ROOT = Path(__file__).parents[1]
CATEGORY = issue_status.CATEGORIES
EXPECTED = {
    "queued.idle": "Todo", "planning.idle": "Todo",
    "planning.agent_running": "In progress", "planning.waiting_human": None,
    "provisioning.idle": "In progress", "provisioning.waiting_human": None,
    "development.agent_running": "In progress", "development.waiting_ci": "In progress",
    "development.fix_needed": "In progress", "development.waiting_human": None,
    "handoff.awaiting_submission": "In progress", "handoff.review_due": "In progress",
    "handoff.agent_running": "In progress", "handoff.building_upstream_branch": "In progress",
    "handoff.waiting_ci": "In progress", "handoff.preparing_submission": "In progress",
    "handoff.waiting_human": None, "handoff.waiting_upstream_pr": "In review",
    "upstream_review.waiting_ci": "In review", "upstream_review.fix_needed": "In review",
    "upstream_review.agent_running": "In review", "upstream_review.waiting_human": None,
    "release_wait.idle": "Done", "release_wait.waiting_human": None,
    "released.idle": None, "parked.idle": "Not planned", "closed.idle": "Not planned",
}


def issue_object(number, status="Backlog", labels=(INTAKE_LABEL,), state="open"):
    category = {"Backlog": "backlog", "Todo": "planned", "In progress": "started",
                "In review": "started", "Done": "completed", "Not planned": "not_planned"}[status]
    return {"id": 1000 + number, "number": number, "state": state,
            "labels": [{"name": name} for name in labels],
            "status": {"id": 1, "name": status, "category": category}}


class FakeGitHub:
    """The issues of the control repository, with the status behavior of the
    preview: setting Done or Not planned closes the issue, an open status
    reopens it."""

    def __init__(self, issues, *, preview=True, fail_patch=(), list_status=True):
        self.issues = {i["number"]: copy.deepcopy(i) for i in issues}
        self.preview, self.fail_patch, self.list_status = preview, set(fail_patch), list_status
        self.calls = []

    def writes(self):
        return [c for c in self.calls if c[0] != "GET"]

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
            return items
        number = int(path.split("/issues/")[1].split("/")[0])
        issue = self.issues[number]
        if method == "GET":
            return copy.deepcopy(issue)
        if path.endswith("/labels") and method == "POST":
            issue["labels"] += [{"name": n} for n in body["labels"]]
            return issue["labels"]
        if "/labels/" in path and method == "DELETE":
            issue["labels"] = [x for x in issue["labels"] if x["name"] != path.rsplit("/", 1)[1]]
            return issue["labels"]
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

    def test_human_waits_keep_the_status_and_paused_keeps_it_in_every_state(self):
        for key, state in lifecycle.LIFECYCLE.items():
            if state.kind == "human_wait":
                self.assertIsNone(issue_status.STATE_STATUS[key], key)
            phase, activity = key.split(".")
            record = rec(phase, activity, paused=True)
            self.assertIsNone(issue_status.desired(record)[0], key)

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
        run([rec("upstream_review", "waiting_ci", number=1)], github)
        self.assertEqual([c[2] for c in github.writes()], [{"status": "In review"}])

    def test_drift_is_corrected_on_every_tick(self):
        github = FakeGitHub([issue_object(12, "In progress")])
        # GitHub moved the status itself, for a linked pull request.
        github.issues[12]["status"] = {"id": 3, "name": "In review", "category": "started"}
        run([rec("development", "waiting_ci")], github)
        self.assertEqual(github.issues[12]["status"]["name"], "In progress")

    def test_a_kept_status_and_a_paused_contribution_write_nothing(self):
        for record in (rec("release_wait", "waiting_human"), rec("released", "idle"),
                       rec("development", "waiting_ci", paused=True)):
            github = FakeGitHub([issue_object(12, "Done", state="closed")])
            run([record], github)
            self.assertEqual(github.writes(), [])
        # A wait keeps an open status, but reopens a closed issue of a phase in progress.
        github = FakeGitHub([issue_object(12, "In review")])
        run([rec("development", "waiting_human")], github)
        self.assertEqual(github.writes(), [])
        github = FakeGitHub([issue_object(12, "Not planned", state="closed")])
        run([rec("development", "waiting_human")], github)
        self.assertEqual([c[2] for c in github.writes()], [{"status": "In progress"}])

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
        self.assertEqual((issue["status"]["name"], issue["state"]), ("Todo", "open"))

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
        self.assertEqual(github.issues[12]["status"]["name"], "In progress")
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


class TestClosedTrackingIssues(unittest.TestCase):
    """Done and Not planned close the issue; the contribution lives on."""

    def tick(self, record, comments=(), issues=(), tracking=None):
        number = record["tracking_issue"]["number"]
        closed = dict(issue_object(number, "Not planned", state="closed"),
                      body=record["tracking_issue"]["description"])
        return controller.tick(
            contributions={"c": copy.deepcopy(record)}, operations={}, consumed={}, projects={},
            policy=POLICY, inputs=controller.Inputs(
                now=datetime.fromisoformat(NOW), issues=list(issues), comments=list(comments),
                tracking_issues={number: closed} if tracking is None else tracking,
                pressure=reconcile.capacity.Pressure(ok=True)))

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
        output = reconcile.tick(
            None, reconcile.Snapshot({"c": copy.deepcopy(record)}, {}, {}, {}, {}),
            policy=POLICY, now=datetime.fromisoformat(NOW), publications=[],
            pressure=reconcile.capacity.Pressure(ok=False, reason="none"),
            observe=False, dispatcher_runs=[], queue_works={},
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

    def test_the_collector_lists_open_intake_issues_only_and_reads_every_tracking_issue(self):
        class Recording:
            def __init__(self):
                self.paths = []

            def paginate(self, path, **kwargs):
                self.paths.append(path)
                if "/comments" in path:
                    return [{"id": 5, "body": "/upstreaming resume revision=1", "user": {
                        "id": 1, "login": "o"}}]
                return []

        api = Recording()
        collect.intake_issues(api)
        self.assertIn("state=open", api.paths[0])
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

    def test_the_controller_sets_statuses_with_the_issue_token(self):
        import yaml
        controller_yml = yaml.safe_load((ROOT / ".github/workflows/controller.yml").read_text())
        step = next(s for s in controller_yml["jobs"]["reconcile"]["steps"]
                    if s.get("name") == "Set the status and labels of the tracking issues")
        self.assertEqual(step["env"]["GH_TOKEN"],
                         "${{ steps.issue-token.outputs.token || steps.issue-token-retry.outputs.token }}")
        self.assertTrue(step["continue-on-error"])
        self.assertIn("python -m issue_status", step["run"])
        self.assertNotIn("github.token", json.dumps(step))
        self.assertNotIn("secrets.GITHUB_TOKEN", json.dumps(step))


if __name__ == "__main__":
    unittest.main()
