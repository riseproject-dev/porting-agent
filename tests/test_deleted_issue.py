# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""A deleted tracking issue withdraws its contribution and never fails the tick."""
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

import collect
import issue_status
import lifecycle
import status_ledger
from controller import command_feedback
from controller.steps import decide as controller
from tests.helpers import NOW, contribution, policy

T = datetime.fromisoformat(NOW)
CONTROL = collect.CONTROL_REPO


def _issue(number, cid, **over):
    rec = contribution(contribution_id=cid, project_id=cid.split("/")[0], **over)
    rec["tracking_issue"] = dict(rec["tracking_issue"], id=5000 + number, number=number)
    return rec


class GoneApi:
    """The control repository: issues in ``deleted`` answer 410 on every read,
    ``flaky`` answers 404 on the comments list only, the rest are readable."""

    def __init__(self, deleted=(), flaky=()):
        self.deleted, self.flaky, self.calls = set(deleted), set(flaky), []

    def _number(self, path):
        return int(path.split("/issues/")[1].split("/")[0].split("?")[0])

    def get(self, path):
        self.calls.append(("GET", path))
        if self._number(path) in self.deleted:
            raise collect.CollectError(f"GET {path}: HTTP 410", status=410)
        return {"id": 5000 + self._number(path), "number": self._number(path), "labels": []}

    def paginate_all(self, path, **kwargs):
        if kwargs.get("report") is not None:
            kwargs["report"]["pages"] = 1
        return self.paginate(path)

    def paginate(self, path, **_kwargs):
        self.calls.append(("GET", path))
        n = self._number(path)
        if n in self.deleted or n in self.flaky:
            raise collect.CollectError(f"GET {path}: HTTP 404", status=404)
        return []


class TestCollect(unittest.TestCase):
    def test_deleted_issue_is_collected_not_raised(self):
        api, deleted = GoneApi(deleted={54}), set()
        issues = collect.tracking_issues(
            api, [_issue(54, "a--b/54"), _issue(7, "c--d/7")], [], deleted)
        self.assertEqual(deleted, {54})
        self.assertEqual(sorted(issues), [7])
        with self.assertRaises(collect.CollectError):
            collect.tracking_issues(api, [_issue(54, "a--b/54")], [])

    def test_comments_of_a_deleted_issue_are_skipped(self):
        api, deleted = GoneApi(deleted={54}), {54}
        self.assertEqual(collect.command_comments(api, [54, 7], None, deleted), [])
        self.assertFalse([c for c in api.calls if "/issues/54" in c[1]])

    def test_comments_404_with_the_issue_gone_confirms_the_deletion(self):
        api, deleted = GoneApi(deleted={54}), set()
        collect.command_comments(api, [54, 7], None, deleted)
        self.assertEqual(deleted, {54})

    def test_transient_comments_404_with_a_readable_issue_does_not_withdraw(self):
        api, deleted = GoneApi(flaky={54}), set()
        with self.assertRaises(collect.CollectError):
            collect.command_comments(api, [54], None, deleted)
        self.assertEqual(deleted, set())
        self.assertFalse(collect.issue_deleted(api, 54))
        self.assertTrue(collect.issue_deleted(GoneApi(deleted={54}), 54))


class TestTick(unittest.TestCase):
    def tick(self, records, deleted):
        raws = {r["tracking_issue"]["number"]: {
            "id": r["tracking_issue"]["id"], "number": r["tracking_issue"]["number"],
            "body": "request", "labels": [{"name": "upstreaming-request"}]}
            for r in records.values() if r["tracking_issue"]["number"] not in deleted}
        return controller.tick(
            contributions=records, consumed={}, projects={}, policy=policy(),
            inputs=controller.Inputs(now=T, tracking_issues=raws,
                                     deleted_issues=frozenset(deleted)))

    def test_a_deleted_issue_withdraws_from_any_state_and_the_others_go_on(self):
        gone = _issue(54, "baseplate--resvg/54", activity="waiting_ci")
        other = _issue(7, "linka--d2vm/7", activity="waiting_ci")
        other["upstream"] = dict(other["upstream"], full_name="linka/d2vm")
        res = self.tick({"gone": gone, "other": other}, {54})
        finals = {v["contribution_id"]: v for k, v in res.staged if k == "contributions"}
        withdrawn = finals["baseplate--resvg/54"]
        self.assertEqual((withdrawn["phase"], withdrawn["terminal_reason"]),
                         ("closed", "withdrawn"))
        self.assertIsNone(withdrawn["active_task"])
        self.assertNotEqual(finals.get("linka--d2vm/7", other)["phase"], "closed")
        self.assertEqual([v["kind"] for k, v in res.staged if k == "events"],
                         ["withdraw_deleted_issue"])
        self.assertEqual(res.report["intake"][-1]["decision"], "withdrawn")

    def test_every_non_terminal_state_withdraws(self):
        for key, state in lifecycle.LIFECYCLE.items():
            if state.kind == "terminal":
                self.assertNotIn("withdraw_deleted_issue", [v for v, _ in state.transitions])
            else:
                self.assertIn("withdraw_deleted_issue", [v for v, _ in state.transitions], key)

    def test_a_readable_issue_is_not_withdrawn(self):
        rec = _issue(54, "baseplate--resvg/54")
        res = self.tick({"c": rec}, set())
        self.assertFalse([1 for k, v in res.staged
                          if k == "events" and v["kind"] == "withdraw_deleted_issue"])


class WriteApi:
    """Records every request; the issue is deleted (410 on every read)."""

    def __init__(self):
        self.calls = []

    def request(self, method, path, body=None):
        self.calls.append((method, path))
        if method == "GET":
            raise status_ledger.LedgerError("ledger API HTTP 410", 410)
        raise AssertionError(f"write on a deleted issue: {method} {path}")


class TestNoWrites(unittest.TestCase):
    def test_ledger_posts_nothing_on_a_deleted_issue(self):
        record = _issue(54, "baseplate--resvg/54", phase="closed", activity="idle",
                        terminal_reason="withdrawn", fork=None)
        event = {"schema_version": 1, "contribution_id": record["contribution_id"],
                 "sequence": 4, "at": NOW, "kind": "withdraw_deleted_issue",
                 "from": {"phase": "development", "activity": "waiting_ci"},
                 "to": {"phase": "closed", "activity": "idle"},
                 "cause": {"type": "observation", "id": "issue-5054"},
                 "revision_bumped": False}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cpath = root / ".state/contributions/baseplate--resvg--54.json"
            epath = root / ".state/events/baseplate--resvg--54/00000004.json"
            cpath.parent.mkdir(parents=True)
            epath.parent.mkdir(parents=True)
            cpath.write_text(json.dumps(record))
            epath.write_text(json.dumps(event))
            api = WriteApi()
            real = status_ledger.Api
            status_ledger.Api = lambda token: api
            real_notifies = status_ledger.notifies
            status_ledger.notifies = lambda *a, **k: True
            try:
                receipts = status_ledger.publish(root, {}, "t", "https://run")
            finally:
                status_ledger.Api, status_ledger.notifies = real, real_notifies
        self.assertEqual([r["status"] for r in receipts], ["issue_deleted"])
        self.assertTrue(all(m == "GET" for m, _ in api.calls))

    def test_a_transient_comments_404_is_not_a_deletion(self):
        class Flaky:
            def request(self, method, path, body=None):
                if path.endswith("/comments?per_page=100"):
                    raise status_ledger.LedgerError("ledger API HTTP 404", 404)
                return {"number": 54}

        error = status_ledger.LedgerError("ledger API HTTP 404", 404)
        self.assertFalse(status_ledger.issue_gone(Flaky(), 54, error))
        self.assertTrue(status_ledger.issue_gone(
            WriteApi(), 54, error))
        self.assertFalse(status_ledger.issue_gone(
            WriteApi(), 54, status_ledger.LedgerError("HTTP 500", 500)))

    def test_command_feedback_module_uses_the_deleted_check(self):
        self.assertIs(command_feedback.issue_gone, status_ledger.issue_gone)

    def test_issue_status_writes_nothing_on_a_deleted_issue(self):
        record = _issue(54, "baseplate--resvg/54", phase="closed", activity="idle",
                        terminal_reason="withdrawn", fork=None)

        class Api:
            def __init__(self):
                self.calls = []

            def request(self, method, path, body=None):
                self.calls.append((method, path))
                if method != "GET":
                    raise AssertionError(f"write on a deleted issue: {method} {path}")
                if "/issues/54" in path:
                    raise issue_status.StatusError("HTTP 410", 410)
                return []

            def graphql(self, query, variables):
                if query is not issue_status.BOARD_QUERY:
                    raise AssertionError("write to the project for a deleted issue")
                raise issue_status.StatusError("no project")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cpath = root / ".state/contributions/baseplate--resvg--54.json"
            cpath.parent.mkdir(parents=True)
            cpath.write_text(json.dumps(record))
            api = Api()
            receipts = issue_status.project(root, api, emit=lambda _m: None)
        self.assertEqual([r.get("result") for r in receipts], ["issue_deleted"])


if __name__ == "__main__":
    unittest.main()
