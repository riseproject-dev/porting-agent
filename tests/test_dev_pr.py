# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Same-fork development PR creation is exact and idempotent.

A published head gets its development PR before CI is awaited:
`development.waiting_ci` requires it. The controller opens it itself
(``dev_pr.open_pr``): it reads the open pull requests of the development
branch first, adopts the one that carries the contribution's marker without
writing, creates it otherwise, and reads it back. CI on a recorded PR whose
head got no workflow run is started by closing and reopening the PR
(``dev_pr.bootstrap_ci``)."""
import base64
import copy
import hashlib
import unittest
from datetime import datetime
from unittest.mock import patch

from pipeline import collect, commands, dev_pr, effects, engine, lifecycle
from pipeline.steps import decide as controller
from tests.helpers import (
    NOW,
    SHA_A,
    SHA_B,
    apply_command,
    contribution,
    policy,
    refusal,
)

FORK = "riseproject-upstreaming/proj"
MARKER = f"<!-- upstreaming-development:example--proj/12:r2:{SHA_B} -->"
OPEN = policy(read_only=False)
T0 = datetime.fromisoformat(NOW)


def published(activity="fix_needed", **over):
    """A record whose head ``SHA_B`` on the branch is published but has no
    recorded development PR."""
    rec = contribution(phase="development", activity=activity, revision=2,
                       plan_evidence_id="plan-1", scope_paths=[".github/workflows/build.yml"])
    rec["fork"] = {"repository_id": 9, "name": FORK, "head_ref": "riscv64-dev",
                   "head_sha": SHA_B, "pr_number": None}
    rec.update(over)
    return rec


def recorded(**over):
    """A record that waits for CI on its recorded development PR 4."""
    rec = published("waiting_ci")
    rec["fork"]["pr_number"] = 4
    rec.update(over)
    return rec


class FakeApi:
    """The fork as the development PR calls read and write it."""

    def __init__(self, rec, existing=False):
        self.rec, self.existing = rec, existing
        # The branches whose copy of the workflow is unsafe.
        self.unsafe_refs: set[str] = set()
        self.calls = []            # every read and write, in order
        self.writes = []
        self.workflow_active = existing
        self.workflows_registered = existing
        self.actions_enabled = True
        self.repository_id, self.parent_id = 9, 1
        self.branch_head = SHA_B
        self.runs: list[dict] = []
        self.pr = {"id": 77, "number": 4,
                   "html_url": "https://github.com/riseproject-upstreaming/proj/pull/4",
                   "state": "open", "body": dev_pr.body(rec, SHA_B),
                   "head": {"sha": SHA_B, "ref": "riscv64-dev", "repo": {"id": 9}},
                   "base": {"ref": "main"}}
        # A second open pull request of the branch, when there is one.
        self.second: dict | None = None
        # What the list of open pull requests answers instead of a list.
        self.inventory = None

    def open_pulls(self):
        if self.inventory is not None:
            return self.inventory
        pulls = [self.pr] if self.existing and self.pr["state"] == "open" else []
        return pulls + ([self.second] if self.second else [])

    def paginate_all(self, path, *, key=None, **_kwargs):
        found = self.get(path)
        return found[key] if key else found

    def get(self, path):
        self.calls.append(("GET", path))
        if path == f"/repos/{FORK}":
            return {"id": self.repository_id, "full_name": FORK, "default_branch": "main",
                    "archived": False, "fork": True,
                    "parent": {"id": self.parent_id, "full_name": "example/proj"}}
        if path == f"/repos/{FORK}/branches/riscv64-dev":
            return {"name": "riscv64-dev", "commit": {"sha": self.branch_head,
                                                    "commit": {"tree": {"sha": "d" * 40}},
                                                    "parents": []}}
        # The same workflow on every branch of the fork.
        if path.startswith(f"/repos/{FORK}/contents/.github/workflows?ref="):
            return [{"type": "file", "name": "build.yml", "path": ".github/workflows/build.yml"}]
        if path.startswith(f"/repos/{FORK}/contents/.github/workflows/build.yml?ref="):
            text = "name: CI\npermissions: {contents: read}\njobs: {}\n"
            if path.rsplit("?ref=", 1)[1] in self.unsafe_refs:
                text = "name: CI\non: push\npermissions: {contents: write}\njobs: {}\n"
            return {"type": "file", "encoding": "base64",
                    "content": base64.b64encode(text.encode()).decode()}
        if path == f"/repos/{FORK}/actions/workflows?per_page=100":
            workflows = ([{"path": ".github/workflows/build.yml",
                           "state": "active" if self.workflow_active else "disabled_manually"}]
                         if self.workflows_registered else [])
            return {"total_count": len(workflows), "workflows": workflows}
        if path.startswith(f"/repos/{FORK}/actions/runs?head_sha="):
            return {"total_count": len(self.runs), "workflow_runs": self.runs}
        if path == f"/repos/{FORK}/pulls?state=all&per_page=100":
            return [self.pr] if self.existing else []
        if path.startswith(f"/repos/{FORK}/pulls?state=open&"):
            return self.open_pulls()
        if path == f"/repos/{FORK}/pulls/4":
            return self.pr
        raise AssertionError(path)

    def write(self, method, path, value):
        self.calls.append((method, path))
        self.writes.append((method, path, value))
        if path.endswith("/actions/permissions"):
            was_enabled = self.actions_enabled
            self.actions_enabled = value["enabled"]
            if was_enabled is False and self.actions_enabled is True:
                self.workflows_registered = True
                self.workflow_active = True
        if path.endswith("/enable"):
            self.workflow_active = True
        return {}

    def mutate(self, method, path, value):
        self.calls.append((method, path))
        self.writes.append((method, path, value))
        if method == "PATCH":
            self.pr["state"] = value["state"]
        return self.pr


def open_pr(api, rec=None, head=SHA_B):
    """``dev_pr.open_pr`` against ``api``, with the workflows of the fork
    configured through the same fake."""
    with patch("pipeline.dev_pr.Api", side_effect=AssertionError("the API is given")), \
            patch("pipeline.dev_pr.provisioning.WriteApi", return_value=api):
        return dev_pr.open_pr(rec or api.rec, head, "token", api=api)


def bootstrap(api, rec=None):
    with patch("pipeline.dev_pr.Api", side_effect=AssertionError("the API is given")), \
            patch("pipeline.dev_pr.provisioning.WriteApi", return_value=api):
        return dev_pr.bootstrap_ci(rec or api.rec, "token", api=api)


def pr_writes(api):
    """The writes to pull requests and refs (not the workflow settings)."""
    return [(method, path) for method, path, _value in api.writes
            if "/pulls" in path or "/git/" in path or "/issues/" in path]


class TestMarkerAndBody(unittest.TestCase):
    def test_the_marker_names_the_contribution_its_revision_and_the_head(self):
        rec = published()
        self.assertEqual(dev_pr.marker(rec, SHA_B), MARKER)
        self.assertTrue(MARKER.startswith(dev_pr.marker_prefix(rec["contribution_id"])))
        self.assertNotEqual(dev_pr.marker(rec, SHA_A), MARKER)
        self.assertNotEqual(dev_pr.marker(dict(rec, revision=3), SHA_B), MARKER)
        # The prefix of another contribution is never a prefix of this one.
        self.assertNotIn(dev_pr.marker_prefix("example--proj/1"), MARKER)

    def test_the_development_pr_body_is_short_and_keeps_its_marker(self):
        text = dev_pr.body(published(), SHA_B)
        self.assertLess(len(text), 600)
        self.assertIn("## riscv64 development", text)
        self.assertIn("This is not an upstream submission.", text)
        self.assertIn("- Tracking issue: [`riseproject-dev/porting-agent#12`](https://github.com/riseproject-dev/porting-agent/issues/12)", text)
        self.assertIn("- Verified plan: `plan-1`", text)
        self.assertIn("<details>\n<summary>Allowed paths</summary>", text)
        self.assertNotIn("wheel", text)
        self.assertTrue(text.endswith(MARKER))

    def test_the_states_that_open_the_pr_are_the_rows_of_the_table(self):
        rows = {state for state in lifecycle.LIFECYCLE
                if any(e.verb == "open_development_pr" for e in lifecycle.state_edges(state))}
        self.assertEqual(set(dev_pr.OPEN_STATES), rows)


class TestOpenPR(unittest.TestCase):
    def test_create_and_read_back_exact_same_fork_pr(self):
        api = FakeApi(published())
        result = open_pr(api)
        self.assertEqual((result["pr_number"], result["head_sha"], result["pr_id"],
                          result["repository"], result["repository_id"], result["base_ref"],
                          result["adopted"]),
                         (4, SHA_B, 77, FORK, 9, "main", False))
        [(method, path, value)] = [w for w in api.writes if w[0] == "POST"]
        self.assertEqual(path, f"/repos/{FORK}/pulls")
        self.assertEqual((value["head"], value["base"], value["draft"],
                          value["maintainer_can_modify"]),
                         ("riscv64-dev", "main", False, False))
        self.assertEqual(value["body"], dev_pr.body(api.rec, SHA_B))

    def test_the_open_pull_requests_are_read_before_the_write_and_the_pr_after(self):
        api = FakeApi(published())
        open_pr(api)
        order = [call for call in api.calls if "/pulls" in call[1]]
        inventory = next(i for i, (_m, path) in enumerate(order)
                         if path.startswith(f"/repos/{FORK}/pulls?state=open&"))
        create = order.index(("POST", f"/repos/{FORK}/pulls"))
        read_back = order.index(("GET", f"/repos/{FORK}/pulls/4"))
        self.assertLess(inventory, create)
        self.assertLess(create, read_back)
        # The inventory is of the open PRs into the base; their head is
        # matched by repository id, not by the head filter of GitHub.
        query = order[inventory][1]
        self.assertNotIn("head=", query)
        self.assertIn("base=main", query)
        # The fork identity and the branch head are read before any write.
        first_write = next(i for i, (method, _p) in enumerate(api.calls) if method != "GET")
        reads = [path for _m, path in api.calls[:first_write]]
        self.assertIn(f"/repos/{FORK}", reads)
        self.assertIn(f"/repos/{FORK}/branches/riscv64-dev", reads)

    def test_the_development_pr_names_no_wheel(self):
        api = FakeApi(published())
        open_pr(api)
        pr_write = next(call for call in api.writes if call[0] == "POST")
        self.assertEqual(pr_write[2]["title"], "CI: develop riscv64 support")
        self.assertIn("## riscv64 development", pr_write[2]["body"])
        self.assertNotIn("wheel", pr_write[2]["body"])

    def test_existing_marked_pr_is_adopted_without_a_write(self):
        api = FakeApi(published(), existing=True)
        result = open_pr(api)
        self.assertEqual((result["pr_number"], result["adopted"]), (4, True))
        self.assertEqual(api.writes, [])
        # It is still read back.
        self.assertIn(("GET", f"/repos/{FORK}/pulls/4"), api.calls)

    def test_a_retried_create_accepts_the_body_its_marker_wrote(self):
        """A create whose answer was lost, made before a change of the body
        wording, is found by its marker on the next pass and adopted with the
        body it wrote."""
        api = FakeApi(published(), existing=True)
        api.pr["body"] = "## riscv64 wheel development\n\n" + MARKER
        result = open_pr(api)
        self.assertEqual((result["pr_number"], result["adopted"]), (4, True))
        self.assertEqual(api.writes, [])

    def test_a_pr_of_another_revision_or_head_is_adopted(self):
        api = FakeApi(published(), existing=True)
        api.pr["body"] = f"older wording\n<!-- upstreaming-development:example--proj/12:r1:{SHA_A} -->"
        result = open_pr(api)
        self.assertEqual((result["pr_number"], result["adopted"]), (4, True))
        self.assertFalse([w for w in api.writes if w[0] == "POST"])

    def test_anything_else_is_refused_and_nothing_is_created(self):
        other = f"<!-- upstreaming-development:example--other/3:r2:{SHA_B} -->"
        for body, second in (("a foreign pull request", None), (other, None), ("", None),
                             (MARKER, MARKER.replace("r2", "r1")),
                             (MARKER, "a foreign pull request")):
            with self.subTest(body=body, second=second):
                api = FakeApi(published(), existing=True)
                api.pr["body"] = body
                if second is not None:
                    api.second = dict(api.pr, id=78, number=5, body=second)
                with self.assertRaisesRegex(dev_pr.DevPRError, "ambiguous or unrelated"):
                    open_pr(api)
                self.assertEqual(pr_writes(api), [])

    def test_a_malformed_inventory_is_refused(self):
        for inventory in ({"message": "Not Found"}, "text"):
            with self.subTest(inventory=inventory):
                api = FakeApi(published())
                api.inventory = inventory
                with self.assertRaisesRegex(dev_pr.DevPRError, "inventory is malformed"):
                    open_pr(api)
                self.assertEqual(pr_writes(api), [])

    def test_new_registration_reopens_existing_marked_pr_once(self):
        api = FakeApi(published(), existing=True)
        api.workflows_registered = False
        api.workflow_active = False
        result = open_pr(api)
        self.assertEqual(result["pr_number"], 4)
        self.assertEqual([call[2]["state"] for call in api.writes if call[0] == "PATCH"],
                         ["closed", "open"])
        self.assertFalse([w for w in api.writes if w[0] == "POST" and w[1].endswith("/pulls")])
        # A PR created now saw the workflows: it is not reopened.
        api = FakeApi(published())
        api.workflows_registered = False
        api.workflow_active = False
        open_pr(api)
        self.assertEqual([w for w in api.writes if w[0] == "PATCH"], [])

    def test_another_repository_at_the_fork_name_is_refused_before_any_write(self):
        for name, change in (("id", {"repository_id": 10}), ("parent", {"parent_id": 7})):
            with self.subTest(changed=name):
                api = FakeApi(published())
                vars(api).update(change)
                with self.assertRaisesRegex(dev_pr.DevPRError, "fork identity changed"):
                    open_pr(api)
                self.assertEqual(api.writes, [])

    def test_a_branch_at_another_head_is_refused_before_any_write(self):
        api = FakeApi(published())
        api.branch_head = SHA_A
        with self.assertRaisesRegex(dev_pr.DevPRError, "development branch head changed"):
            open_pr(api)
        self.assertEqual(api.writes, [])
        # The head is the one the controller read, not the recorded one.
        api = FakeApi(published())
        with self.assertRaisesRegex(dev_pr.DevPRError, "development branch head changed"):
            open_pr(api, head=SHA_A)
        self.assertEqual(api.writes, [])

    def test_a_missing_branch_without_an_old_pr_is_refused(self):
        from pipeline.collect import CollectError

        api = FakeApi(published())
        real = api.get

        def get(path):
            if path.endswith("/branches/riscv64-dev"):
                raise CollectError(f"GET {path}: HTTP 404")
            return real(path)

        api.get = get
        with self.assertRaisesRegex(dev_pr.DevPRError, "development branch head changed"):
            open_pr(api)
        self.assertEqual(api.writes, [])

    def test_the_result_is_returned_only_on_a_matching_read_back(self):
        mismatches = {
            "closed": {"state": "closed"},
            "another head": {"head": {"sha": SHA_A, "ref": "riscv64-dev", "repo": {"id": 9}}},
            "another branch": {"head": {"sha": SHA_B, "ref": "riscv64", "repo": {"id": 9}}},
            "another repository": {"head": {"sha": SHA_B, "ref": "riscv64-dev",
                                            "repo": {"id": 10}}},
            "another base": {"base": {"ref": "develop"}},
            "no marker": {"body": "## riscv64 development"},
            "the marker of another contribution": {
                "body": f"<!-- upstreaming-development:example--other/3:r2:{SHA_B} -->"},
        }
        for name, change in mismatches.items():
            with self.subTest(read_back=name):
                api = FakeApi(published())
                created = copy.deepcopy(api.pr)
                api.pr.update(change)
                # The create answers the PR as asked for; the read-back shows
                # what GitHub holds.
                api.mutate = lambda method, path, value, api=api, created=created: (
                    api.writes.append((method, path, value)) or created)
                with self.assertRaisesRegex(dev_pr.DevPRError, "readback mismatch"):
                    open_pr(api)

    def test_the_api_admits_only_the_writes_of_a_development_pr(self):
        api = dev_pr.Api(token="t", opener=lambda *_a, **_k: self.fail("no request"))
        api.comment_prs = {3}
        refused = (
            ("PUT", f"/repos/{FORK}/pulls/4/merge", {}),
            ("DELETE", f"/repos/{FORK}", None),
            ("PATCH", f"/repos/{FORK}", {"private": False}),
            ("POST", f"/repos/{FORK}/git/refs", {"ref": "refs/heads/riscv64", "sha": SHA_A}),
            ("POST", f"/repos/{FORK}/git/refs", {"ref": "refs/heads/riscv64-dev", "sha": "abc"}),
            ("POST", f"/repos/{FORK}/git/refs",
             {"ref": "refs/heads/riscv64-dev", "sha": SHA_A, "force": True}),
            ("PATCH", f"/repos/{FORK}/git/refs/heads/riscv64-dev", {"sha": SHA_A, "force": True}),
            ("DELETE", f"/repos/{FORK}/git/refs/heads/riscv64-dev", None),
            ("DELETE", f"/repos/{FORK}/git/refs/heads/riscv64", None),
            ("DELETE", f"/repos/{FORK}/git/refs/heads/main", None),
            ("POST", f"/repos/{FORK}/issues/4/comments", {"body": "x"}),
            ("POST", f"/repos/{FORK}/pulls/../../../other/repo/pulls", {}),
            ("POST", "/user/repos", {}),
        )
        for method, path, value in refused:
            with self.subTest(method=method, path=path), \
                    self.assertRaisesRegex(dev_pr.DevPRError, "unsupported"):
                api.mutate(method, path, value)


class TestBootstrapCI(unittest.TestCase):
    def test_a_silent_head_is_closed_and_reopened_and_read_back(self):
        api = FakeApi(recorded(), existing=True)
        result = bootstrap(api)
        self.assertEqual((result["pr_number"], result["head_sha"], result["reopened"],
                          result["repository"]), (4, SHA_B, True, FORK))
        self.assertEqual(pr_writes(api), [("PATCH", f"/repos/{FORK}/pulls/4")] * 2)
        self.assertEqual([w[2]["state"] for w in api.writes if w[0] == "PATCH"],
                         ["closed", "open"])
        # Read first, written, then read back.
        paths = [path for _m, path in api.calls]
        runs = next(i for i, path in enumerate(paths) if "/actions/runs?head_sha=" in path)
        self.assertIn(f"head_sha={SHA_B}", paths[runs])
        # A push run of another workflow is no CI start: only PR runs count.
        self.assertIn("event=pull_request", paths[runs])
        first_write = next(i for i, (method, _p) in enumerate(api.calls) if method != "GET")
        self.assertLess(runs, first_write)
        self.assertEqual(api.calls[-1], ("GET", f"/repos/{FORK}/pulls/4"))

    def test_a_head_that_has_a_run_by_now_is_not_written(self):
        api = FakeApi(recorded(), existing=True)
        api.runs = [{"id": 9, "head_sha": SHA_B}]
        result = bootstrap(api)
        self.assertEqual((result["pr_number"], result["reopened"]), (4, False))
        self.assertEqual(api.writes, [])
        self.assertEqual(api.calls[-1], ("GET", f"/repos/{FORK}/pulls/4"))

    def test_only_the_recorded_marked_pr_of_the_recorded_head(self):
        other = f"<!-- upstreaming-development:example--other/3:r2:{SHA_B} -->"

        def no_pr(api):
            api.existing = False

        def second(api):
            api.second = dict(api.pr, id=78, number=5)

        def another_number(api):
            api.pr["number"] = 5

        def unrelated(api):
            api.pr["body"] = other

        def unmarked(api):
            api.pr["body"] = "a foreign pull request"

        for change in (no_pr, second, another_number, unrelated, unmarked):
            with self.subTest(case=change.__name__):
                api = FakeApi(recorded(), existing=True)
                change(api)
                with self.assertRaisesRegex(dev_pr.DevPRError,
                                            "missing, ambiguous or unrelated"):
                    bootstrap(api)
                self.assertEqual(api.writes, [])
        api = FakeApi(recorded(), existing=True)
        api.branch_head = SHA_A
        with self.assertRaisesRegex(dev_pr.DevPRError, "development branch head changed"):
            bootstrap(api)
        self.assertEqual(api.writes, [])
        for change in ({"repository_id": 10}, {"parent_id": 7}):
            api = FakeApi(recorded(), existing=True)
            vars(api).update(change)
            with self.assertRaisesRegex(dev_pr.DevPRError, "fork identity changed"):
                bootstrap(api)
            self.assertEqual(api.writes, [])

    def test_a_pr_that_does_not_read_back_open_at_the_head_is_a_failure(self):
        api = FakeApi(recorded(), existing=True)
        # The reopen is refused: the PR stays closed.
        api.mutate = lambda method, path, value: (
            api.writes.append((method, path, value)),
            api.pr.update(state="closed"))[0]
        with self.assertRaisesRegex(dev_pr.DevPRError, "readback mismatch"):
            bootstrap(api)


# --------------------------------------------------------------------------
# The rows of the development PR


def run(rec, outcome=None, minutes=0, **inputs):
    """One controller tick that folds the outcome of the effects pass for
    ``rec``: the result, the record, and the events it staged."""
    from datetime import timedelta

    made = {} if outcome is None else {rec["contribution_id"]: outcome}
    res = controller.tick(contributions={"c": copy.deepcopy(rec)}, consumed={}, policy=OPEN,
                          inputs=controller.Inputs(now=T0 + timedelta(minutes=minutes),
                                                   effects=made, **inputs))
    current = ([value for kind, value in res.staged if kind == "contributions"] or [rec])[-1]
    events = [value for kind, value in res.staged if kind == "events"]
    return res, current, events


def confirmed(rec, api=None):
    """The outcome of the effects pass that opened the PR of ``rec``."""
    api = api or FakeApi(rec)

    class Reader:
        def get(self, path):
            return api.get(path)

    with patch("pipeline.dev_pr.Api", return_value=api), \
            patch("pipeline.dev_pr.provisioning.WriteApi", return_value=api):
        return effects.run_one(rec, effects.DEVELOPMENT_PR, reader=Reader(), evidence={},
                               mint=lambda _permissions, _repositories: "token")


def failed(rec):
    return {"effect": effects.DEVELOPMENT_PR, "status": effects.FAILED,
            "contribution_id": rec["contribution_id"], "revision": rec["revision"],
            "state": engine.state_key(rec), "reason": "DevPRError: development PR API HTTP 502"}


def exhausted(rec=None):
    """Failed calls until `github_failures` is spent: the record in the human
    wait."""
    rec = rec or published()
    for _ in range(lifecycle.budget_limit("github_failures", OPEN)):
        _res, rec, events = run(rec, failed(rec))
    return rec, events


class TestDevelopmentPRRows(unittest.TestCase):
    """The development PR is opened through the rows of the state the
    published head is in."""

    def test_the_pass_opens_the_pr_and_the_tick_records_it(self):
        rec = published()
        outcome = confirmed(rec)
        self.assertEqual((outcome["status"], outcome["pr_number"], outcome["head"],
                          outcome["adopted"]), (effects.CONFIRMED, 4, SHA_B, False))
        res, current, events = run(rec, outcome)
        self.assertEqual(events[0]["kind"], "open_development_pr")
        self.assertEqual((events[0]["details"]["pr_number"], events[0]["details"]["head"]),
                         (4, SHA_B))
        # The PR is open: CI is awaited on it, at the same revision.
        self.assertEqual((engine.state_key(current), current["fork"]["pr_number"],
                          current["revision"]), ("development.waiting_ci", 4, 2))
        # No task is requested by the tick that records the PR.
        self.assertEqual(res.requested_effects, [])

    def test_a_pr_left_by_a_lost_answer_is_adopted_by_the_next_pass(self):
        rec = published()
        api = FakeApi(rec, existing=True)
        outcome = confirmed(rec, api)
        self.assertEqual((outcome["status"], outcome["adopted"]), (effects.CONFIRMED, True))
        self.assertEqual(api.writes, [])
        _res, current, events = run(rec, outcome)
        self.assertEqual((events[0]["kind"], events[0]["details"]["adopted"],
                          current["fork"]["pr_number"]), ("open_development_pr", True, 4))

    def test_a_pr_that_does_not_belong_to_the_contribution_takes_no_row(self):
        rec = published()
        api = FakeApi(rec, existing=True)
        api.pr["body"] = "a foreign pull request"
        outcome = confirmed(rec, api)
        self.assertEqual(outcome["status"], effects.FAILED)
        self.assertIn("ambiguous or unrelated", outcome["reason"])
        _res, current, events = run(rec, outcome)
        self.assertEqual(events, [])
        self.assertEqual((current["fork"]["pr_number"], current["budget"]["github_failures"]["count"],
                          engine.state_key(current)), (None, 1, "development.fix_needed"))

    def test_nothing_is_opened_or_folded_while_paused(self):
        paused = published(paused=True, paused_at=NOW, paused_by="human", paused_reason="x")
        self.assertIsNone(effects.due(paused, OPEN, T0))
        res, current, events = run(paused, dict(failed(paused)))
        self.assertEqual((events, current), ([], paused))
        self.assertFalse(res.report["effects"][0]["folded"])

    def test_spent_calls_wait_for_a_human(self):
        rec, events = exhausted()
        self.assertEqual([e["kind"] for e in events], ["exhaust_github_failures"])
        self.assertEqual(engine.state_key(rec), "development.waiting_human")
        self.assertEqual((rec["pending_human_action"]["kind"],
                          rec["pending_human_action"]["counter"]),
                         (lifecycle.DEVELOPMENT_PR_NOT_OPENED, "github_failures"))
        self.assertEqual(events[0]["details"]["github_failures"],
                         lifecycle.budget_limit("github_failures", OPEN))
        self.assertIsNone(rec["fork"]["pr_number"])
        # Nothing is opened from the wait.
        self.assertIsNone(effects.due(rec, OPEN, T0))
        # The wait can be parked.
        out = apply_command(rec, commands.parse(
            f"/upstreaming park revision={rec['revision']} reason=stuck"), policy_=OPEN)
        self.assertTrue(out.accepted, out.reason)
        # The reminder repeats the pending action from trusted values only.
        details = controller.reminder_details(rec, None, OPEN)
        self.assertEqual(details, {"pending_human_action": lifecycle.DEVELOPMENT_PR_NOT_OPENED,
                                   "requested_at": rec["pending_human_action"]["requested_at"],
                                   "previous_reminder_at": None})

    def test_the_resume_returns_to_the_state_that_opens_it_and_starts_the_count_again(self):
        rec, _events = exhausted()
        out = apply_command(rec, commands.parse(
            f"/upstreaming resume revision={rec['revision']} reason=fixed"), policy_=OPEN)
        self.assertTrue(out.accepted, out.reason)
        self.assertEqual(out.event["kind"], "resume_development")
        self.assertEqual(engine.state_key(out.record), "development.fix_needed")
        self.assertEqual(out.record["revision"], rec["revision"] + 1)
        self.assertEqual(out.restarted["counter"], "github_failures")
        self.assertEqual(out.record["budget"]["github_failures"]["count"], 0)
        # The next pass opens the PR again, and adopts one an unclear call
        # left.
        self.assertEqual(effects.due(out.record, OPEN, T0), effects.DEVELOPMENT_PR)
        api = FakeApi(out.record, existing=True)
        outcome = confirmed(out.record, api)
        self.assertEqual((outcome["adopted"], api.writes), (True, []))
        _res, current, events = run(out.record, outcome, 30)
        self.assertEqual(events[0]["kind"], "open_development_pr")
        self.assertEqual(current["fork"]["pr_number"], 4)

    def test_each_resume_applies_to_its_own_pending_action(self):
        rec, _events = exhausted()
        # No PR is open: the CI wait cannot be resumed, the development is.
        self.assertIsNotNone(refusal(rec, "resume_ci", policy=OPEN, now=NOW))
        for kind in ("ci_interrupted", "development_pr_mismatch"):
            with self.subTest(kind=kind):
                other = dict(rec, pending_human_action=dict(rec["pending_human_action"],
                                                            kind=kind, counter=None))
                self.assertIsNotNone(refusal(other, "resume_ci", policy=OPEN, now=NOW))

    def test_an_outcome_for_a_record_that_changed_is_not_folded(self):
        rec = published()
        outcome = confirmed(rec)
        changes = {
            "revision": dict(rec, revision=3),
            "state": dict(rec, activity="waiting_human", pending_human_action={
                "kind": "task_failed", "requested_at": NOW, "reminded_at": None,
                "escalated_at": None, "counter": None}),
            "pause": dict(rec, paused=True, paused_at=NOW, paused_by="human",
                          paused_reason="x"),
        }
        for why, changed in changes.items():
            with self.subTest(change=why):
                res, current, events = run(changed, outcome)
                self.assertNotIn("open_development_pr", [e["kind"] for e in events])
                self.assertIsNone(current["fork"]["pr_number"])
                self.assertFalse(res.report["effects"][0]["folded"])

    def test_a_task_is_due_once_the_pr_is_recorded(self):
        rec = published()
        res, _current, _events = run(rec)
        self.assertEqual(res.requested_effects, [])
        self.assertIn("the development PR of", res.report["deferred"][0]["why"])
        with_pr = published()
        with_pr["fork"]["pr_number"] = 7
        self.assertIn(controller._actionable(with_pr), ("development_patch",
                                                        "development_repair"))
        res, _current, events = run(with_pr)
        self.assertEqual(len(res.requested_effects), 1)

    def test_no_code_path_records_the_pr_beside_a_row(self):
        self.assertNotIn("development_pr_recorded", engine.BESIDE_ROW)
        setters = {e.verb for e in lifecycle.table_edges()
                   if any(s.split("=")[0] in ("fork", "fork.pr_number")
                          for s in e.transition.effects.sets)}
        self.assertEqual(setters, {"open_development_pr", "provision_fork"})


class TestBootstrapThroughThePass(unittest.TestCase):
    """CI on a recorded PR whose head is silent is started once per head,
    recorded beside the table."""

    def silent(self):
        from datetime import timedelta
        return recorded(updated_at=(T0 - timedelta(
            minutes=effects.CI_BOOTSTRAP_MINUTES)).isoformat())

    def bootstrapped(self, rec, api):
        class Reader:
            def get(self, path):
                return api.get(path)

        with patch("pipeline.dev_pr.Api", return_value=api), \
                patch("pipeline.dev_pr.provisioning.WriteApi", return_value=api):
            return effects.run_one(rec, effects.CI_BOOTSTRAP, reader=Reader(), evidence={},
                                   mint=lambda _permissions, _repositories: "token")

    def test_the_pr_is_reopened_and_the_head_recorded_once(self):
        rec = self.silent()
        self.assertEqual(effects.due(rec, OPEN, T0), effects.CI_BOOTSTRAP)
        api = FakeApi(rec, existing=True)
        outcome = self.bootstrapped(rec, api)
        self.assertEqual((outcome["status"], outcome["head"], outcome["reopened"]),
                         (effects.CONFIRMED, SHA_B, True))
        self.assertEqual([w[2]["state"] for w in api.writes if w[0] == "PATCH"],
                         ["closed", "open"])
        res, current, events = run(rec, outcome)
        self.assertEqual(events, [])
        self.assertEqual((current["ci_bootstrap_head"], engine.state_key(current),
                          current["fork"]["pr_number"]), (SHA_B, "development.waiting_ci", 4))
        # Never again for the head.
        from datetime import timedelta
        self.assertIsNone(effects.due(current, OPEN, T0 + timedelta(hours=10)))

    def test_a_head_with_a_run_is_left_alone(self):
        rec = self.silent()
        api = FakeApi(rec, existing=True)
        api.runs = [{"id": 9, "head_sha": SHA_B}]
        self.assertIsNone(self.bootstrapped(rec, api))
        self.assertEqual(api.writes, [])

    def test_another_contributions_pr_is_never_reopened(self):
        rec = self.silent()
        api = FakeApi(rec, existing=True)
        api.pr["body"] = f"x\n<!-- upstreaming-development:example--other/3:r2:{SHA_B} -->"
        outcome = self.bootstrapped(rec, api)
        self.assertEqual(outcome["status"], effects.FAILED)
        self.assertEqual(api.writes, [])
        # A PR of an older revision or head of this contribution is its PR.
        api = FakeApi(rec, existing=True)
        api.pr["body"] = f"x\n<!-- upstreaming-development:{rec['contribution_id']}:r1:{SHA_A} -->"
        self.assertEqual(self.bootstrapped(rec, api)["status"], effects.CONFIRMED)



class WorkflowApi(FakeApi):
    """A fork whose release workflow the safety check disabled, beside a test
    workflow that passed on the head."""

    BASE = "a" * 40
    RELEASE = ".github/workflows/release.yaml"
    SAFE = ("on:\n  pull_request:\n    branches: [main]\npermissions: {contents: read}\n"
            "jobs:\n  riscv64: {runs-on: ubuntu-latest, steps: []}\n")

    def __init__(self, rec):
        super().__init__(rec, existing=True)
        self.runs = [{"id": 9, "head_sha": SHA_B}]
        self.head_text, self.base_text = self.SAFE, "on: push\njobs: {}\n"
        self.state = "disabled_manually"
        self.unreadable = False

    def get(self, path):
        if path.endswith("/actions/workflows?per_page=100"):
            if self.unreadable:
                raise collect.CollectError(f"GET {path}: HTTP 502")
            return {"total_count": 1, "workflows": [{"path": self.RELEASE, "state": self.state}]}
        if "/contents/.github/workflows" in path:
            text = self.base_text if path.endswith(f"?ref={self.BASE}") else self.head_text
            if "/workflows?ref=" not in path:
                return {"type": "file", "encoding": "base64",
                        "content": base64.b64encode(text.encode()).decode()}
            return [{"type": "file", "name": "release.yaml", "path": self.RELEASE,
                     "sha": hashlib.sha1(text.encode()).hexdigest()}]
        return super().get(path)

    def write(self, method, path, value):
        if path.endswith("/release.yaml/enable"):
            self.state = "active"
        return super().write(method, path, value)


class TestAWorkflowMadeSafeByALaterCommit(unittest.TestCase):
    """`bytecodealliance--componentize-py/130`: `release.yaml`, which holds
    the riscv64 job, was disabled when the development PR opened. The repair
    made it safe, `test.yaml` passed on the new head, and the contribution
    was offered for submission without a riscv64 job in its CI."""

    def recorded(self, **over):
        rec = recorded(**over)
        rec["upstream"].update(base_sha=WorkflowApi.BASE, base_ref="main")
        return rec

    def passed(self, rec, api):
        class Reader:
            def get(self, path):
                return api.get(path)

            def paginate_all(self, path, **kwargs):
                return api.paginate_all(path, **kwargs)

        self.minted = []

        def mint(_permissions, repositories):
            self.minted.append(repositories)
            return "token"

        with patch("pipeline.dev_pr.Api", return_value=api), \
                patch("pipeline.dev_pr.provisioning.WriteApi", return_value=api):
            return effects.run(Reader(), [rec], {}, OPEN, mint, now=T0)

    def test_it_is_enabled_and_the_pr_reopened_once_for_the_head(self):
        gate = self.recorded(phase="handoff", activity="awaiting_submission",
                             last_ci_evidence_id="ci-2-7-1", handoff_request={
                                 "command_id": "observation-ci-2-7-1", "head": SHA_B,
                                 "revision": 2},
                             pending_human_action={
                                 "kind": "submit_upstream", "requested_at": NOW, "counter": None,
                                 "reminded_at": None, "escalated_at": None})
        for rec in (self.recorded(updated_at=NOW), gate):
            with self.subTest(state=engine.state_key(rec)):
                api = WorkflowApi(rec)
                [outcome] = self.passed(rec, api).values()
                self.assertEqual(
                    (outcome["effect"], outcome["status"], outcome["head"], outcome["reopened"],
                     outcome["enabled_workflows"]),
                    (effects.CI_WORKFLOWS, effects.CONFIRMED, SHA_B, True, [api.RELEASE]))
                self.assertEqual(self.minted, [["proj"]])
                self.assertEqual([w[2]["state"] for w in api.writes if w[0] == "PATCH"],
                                 ["closed", "open"])
                self.assertTrue(api.writes[0][1].endswith("/release.yaml/enable"))
                res, current, events = run(rec, outcome)
                self.assertEqual(events, [])
                self.assertEqual(res.report["effects"][0]["verb"], "ci_bootstrap_recorded")
                self.assertEqual((current["ci_bootstrap_head"], engine.state_key(current)),
                                 (SHA_B, engine.state_key(rec)))
                self.assertFalse(effects.workflows_due(current, OPEN))

    def test_any_other_disabled_workflow_is_left_alone(self):
        def unsafe(api):
            api.head_text = api.SAFE.replace("contents: read", "contents: write")

        def unchanged(api):
            api.base_text = api.head_text

        def not_triggered(api):
            api.head_text = api.SAFE.replace("[main]", "[stable]")

        def invalid(api):
            api.head_text = "jobs: ["

        def active(api):
            api.state = "active"

        def unreadable(api):
            api.unreadable = True

        for change in (unsafe, unchanged, not_triggered, invalid, active, unreadable):
            with self.subTest(case=change.__name__):
                rec = self.recorded(updated_at=NOW)
                api = WorkflowApi(rec)
                change(api)
                self.assertEqual(self.passed(rec, api), {})
                self.assertEqual((api.writes, self.minted), ([], []))

    def test_a_paused_record_and_a_started_head_are_not_read(self):
        self.assertTrue(effects.workflows_due(self.recorded(), OPEN))
        for rec in (self.recorded(paused=True), self.recorded(ci_bootstrap_head=SHA_B),
                    self.recorded(activity="fix_needed")):
            self.assertFalse(effects.workflows_due(rec, OPEN))
        self.assertFalse(effects.workflows_due(self.recorded(), policy(read_only=True)))


if __name__ == "__main__":
    unittest.main()
