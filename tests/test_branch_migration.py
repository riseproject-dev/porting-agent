# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The contributions that developed on branches of their own, from when a
fork was shared, move to `riscv64-dev` through the pipeline: the record
migration names `riscv64-dev` with no development PR, and the controller,
opening the development PR of the recorded head (``dev_pr.open_pr``),
creates `riscv64-dev` at that head, opens the new PR into the branch named like the upstream base, closes the old PR
with a link to the new one, and deletes the old branches.

The records are the live ones as committed at f6baa54
(``tests/fixtures/live-branch-migration``)."""

from __future__ import annotations

import base64
import copy
import json
import shutil
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import controller
import dev_pr
import effects
import engine
import schemas
import state
from tests.helpers import NOW, policy

FIXTURE = Path(__file__).parent / "fixtures" / "live-branch-migration"
D2VM = "linka-cloud--d2vm--7.json"
RESVG = "baseplate-admin--resvg-py--54.json"
ZIPCODES = "seanpianka--zipcodes--577.json"
CISO = "closeio--ciso8601--1.json"
# The same records at 2758c75, after a human resumed zipcodes and someone
# retargeted the development PR of resvg-py by hand.
ZIPCODES_RUNNING = "2758c75-seanpianka--zipcodes--577.json"
RESVG_MISMATCH = "2758c75-baseplate-admin--resvg-py--54.json"


def load(name: str) -> dict:
    return json.loads((FIXTURE / name).read_text())


def migrated(names=(D2VM, RESVG, ZIPCODES, CISO)) -> dict[str, list]:
    """The pending record migrations of a checkout holding ``names``."""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / ".state/contributions").mkdir(parents=True)
        for name in names:
            shutil.copy(FIXTURE / name, root / ".state/contributions" / name)
        out: dict[str, list] = {}
        for rel, kind, value in state._pending_record_migrations(root, policy(), now=NOW):
            cid = value["contribution_id"]
            out.setdefault(cid, []).append((kind, value))
        return out


class TestTheRecordMigration(unittest.TestCase):
    def test_the_live_records_move_to_riscv64_dev_without_a_pr(self):
        out = migrated()
        for name, state_name in ((D2VM, "development.waiting_ci"), (RESVG, "development.waiting_ci"),
                                 (ZIPCODES, "development.waiting_human")):
            with self.subTest(name=name):
                before = load(name)
                (kind, record), (event_kind, event) = out[before["contribution_id"]]
                self.assertEqual((kind, event_kind), ("contributions", "events"))
                schemas.validate("contribution", record)
                self.assertEqual(engine.state_key(record), state_name)
                self.assertEqual(record["fork"], {
                    "head_ref": "riscv64-dev", "head_sha": before["fork"]["head_sha"],
                    "name": before["fork"]["name"], "pr_number": None,
                    "repository_id": before["fork"]["repository_id"]})
                # Nothing else changes: the revision, the head, the budgets.
                # (the queue fields of its Result's artifact retire with it, and
                # so does the field that named an open remote operation).
                # The budget is in the shape of the four retry counters, as
                # the field migration writes it.
                self.assertNotIn("active_operation_id", record)
                self.assertEqual(record["budget"], engine.with_defaults(before)[0]["budget"])
                self.assertEqual({k for k in record if record[k] != before[k]}
                                 - {"proposal_artifact"}, {"fork", "updated_at", "budget"})
                self.assertEqual(event["kind"], state.BRANCH_MIGRATED)
                self.assertEqual(event["cause"]["id"], state.BRANCH_MIGRATION)
                self.assertEqual(event["details"]["head_ref"], before["fork"]["head_ref"])
                self.assertEqual(event["details"]["base_ref"], before["fork"]["base_ref"])
                self.assertEqual(event["details"]["pr_number"], 1)
                self.assertEqual([r for r in event["details"]["removed"]
                                  if not r.startswith(("queue_", "proposal_artifact.",
                                                       "budget."))],
                                 ["active_operation_id", "fork.upstream_ref", "fork.base_ref"])
                # The counters the four retry counters replaced are removed.
                self.assertEqual([r for r in event["details"]["removed"]
                                  if r.startswith("budget.")],
                                 ["budget.no_progress_streak", "budget.planning_attempts",
                                  "budget.clusters", "budget.reruns.flaky",
                                  "budget.reruns.interrupted"])
        # A record that already develops on `riscv64-dev` only loses the
        # retired fields.
        (_, record), (_, event) = out["closeio--ciso8601/1"]
        self.assertEqual(event["kind"], state.FIELD_MIGRATED)
        self.assertEqual(record["fork"]["head_ref"], "riscv64-dev")
        self.assertEqual(record["fork"]["pr_number"], 2)

    def test_the_migration_is_idempotent(self):
        out = migrated((D2VM,))
        record = out["linka-cloud--d2vm/7"][0][1]
        self.assertFalse(state.needs_branch_migration(record))
        self.assertFalse(state.needs_field_migration(record))

    def test_a_record_in_another_phase_has_no_migration(self):
        base = load(D2VM)
        for change in ({"phase": "handoff", "activity": "awaiting_submission"},
                       {"phase": "upstream_review", "activity": "waiting_ci"}):
            with self.subTest(change=change), self.assertRaises(state.StateError):
                state.migrate_branch_names(dict(copy.deepcopy(base), **change), now=NOW)

    def test_a_task_on_the_old_branch_is_dropped_and_its_charge_returned(self):
        """The live `seanpianka--zipcodes/577` at 2758c75: a patch task
        requested on its old branch after a human answered its question."""
        rec = load(ZIPCODES_RUNNING)
        new, event = state.migrate_branch_names(rec, now=NOW)
        self.assertEqual(engine.state_key(new), "development.fix_needed")
        self.assertIsNone(new["active_task"])
        self.assertEqual(new["budget"]["attempts_used"], rec["budget"]["attempts_used"] - 1)
        self.assertEqual(new["revision"], rec["revision"])
        self.assertEqual(event["details"]["dropped_task"], rec["active_task"]["dedupe_key"])
        self.assertEqual(event["details"]["returned"], {"task_total": 1})
        # No task is requested before the PR of the head is open.
        self.assertEqual(controller.pushed_head_without_pr(new, {}, None),
                         rec["fork"]["head_sha"])

    def test_the_wait_for_the_mismatched_pr_ends_and_the_retired_operation_field_goes(self):
        """The live `baseplate-admin--resvg-py/54` at 2758c75 waits for its
        development PR that someone retargeted to `master`."""
        rec = load(RESVG_MISMATCH)
        new, event = state.migrate_branch_names(rec, now=NOW)
        self.assertEqual(engine.state_key(new), "development.waiting_ci")
        self.assertIsNone(new["pending_human_action"])
        self.assertEqual(event["details"]["ended_wait"], "development_pr_mismatch")
        # A record that named an open operation of the retired operation
        # machinery loses the field with the branches: nothing fences it.
        opened = dict(copy.deepcopy(load(D2VM)), active_operation_id="op-" + "0" * 24)
        new, event = state.migrate_branch_names(opened, now=NOW)
        self.assertNotIn("active_operation_id", new)
        self.assertIn("active_operation_id", event["details"]["removed"])
        schemas.validate("contribution", new)

    def test_the_controller_opens_the_pr_of_the_recorded_head(self):
        record = migrated((D2VM,))["linka-cloud--d2vm/7"][0][1]
        self.assertEqual(controller.pushed_head_without_pr(record, {}, None),
                         record["fork"]["head_sha"])
        # The effects pass names the same head from its read of the branch,
        # and from the record while `riscv64-dev` does not exist yet.
        live = policy(read_only=False)
        self.assertEqual(effects.due(record, live, datetime.fromisoformat(NOW)),
                         effects.DEVELOPMENT_PR)
        self.assertEqual(effects.pr_head_due(record, None), record["fork"]["head_sha"])


FORK = "riseproject-upstreaming/d2vm"
HEAD = "de00de784a862929ac137c0187118d8473032d04"
# A commit a run launched before the move pushed to the old branch.
PUSHED = "f" * 40
BASE = "7184ff1d93728355fd8c12d75e11ac4b1ef2c6f0"
OLD_DEV, OLD_BASE = "riscv64-linka-cloud-dev", "riscv64-linka-cloud-base"


class Fork:
    """The fork as `git ls-remote` showed it at the migration: `main` and the
    old base branch at the frozen base, the old development branch at the
    head, and the old development PR #1 into the old base branch."""

    def __init__(self, record: dict):
        self.branches = {"main": BASE, OLD_BASE: BASE, OLD_DEV: HEAD}
        self.commits = {BASE, HEAD, PUSHED}
        self.writes: list = []
        self.comments: dict[int, list] = {1: []}
        old_body = dev_pr.body(record, HEAD).replace(f"r{record['revision']}:", "r1:")
        self.pulls = {1: {"id": 101, "number": 1, "state": "open", "body": old_body,
                          "html_url": f"https://github.com/{FORK}/pull/1",
                          "head": {"sha": HEAD, "ref": OLD_DEV, "repo": {"id": 1478286411}},
                          "base": {"ref": OLD_BASE}}}
        self.body = dev_pr.body(record, HEAD)

    def get(self, path):
        if path == f"/repos/{FORK}":
            return {"id": 1478286411, "full_name": FORK, "default_branch": "main",
                    "archived": False, "fork": True,
                    "parent": {"id": 483227586, "full_name": "linka-cloud/d2vm"}}
        if path.startswith(f"/repos/{FORK}/commits/"):
            sha = path.rsplit("/", 1)[1]
            if sha not in self.commits:
                from collect import CollectError
                raise CollectError("HTTP 422")
            return {"sha": sha}
        if path.startswith(f"/repos/{FORK}/branches/"):
            name = path.rsplit("/", 1)[1]
            if name not in self.branches:
                from collect import CollectError
                raise CollectError("HTTP 404")
            return {"name": name, "commit": {"sha": self.branches[name],
                                             "commit": {"tree": {"sha": "d" * 40}}, "parents": []}}
        if path.startswith(f"/repos/{FORK}/contents/.github/workflows?ref="):
            return [{"type": "file", "name": "ci.yaml", "path": ".github/workflows/ci.yaml"}]
        if path.startswith(f"/repos/{FORK}/contents/.github/workflows/ci.yaml?ref="):
            text = ("name: Tests and Build\non:\n  push:\n    tags: [ 'v*' ]\n  pull_request:\n"
                    "    branches: [ main ]\njobs: {tests: {runs-on: ubuntu-latest, steps: []}}\n")
            return {"type": "file", "encoding": "base64",
                    "content": base64.b64encode(text.encode()).decode()}
        if path == f"/repos/{FORK}/actions/workflows?per_page=100":
            return {"total_count": 1, "workflows": [{"path": ".github/workflows/ci.yaml",
                                                     "state": "active"}]}
        if path.startswith(f"/repos/{FORK}/pulls?state=all"):
            return list(self.pulls.values())
        if path.startswith(f"/repos/{FORK}/pulls?"):
            return [p for p in self.pulls.values() if p["state"] == "open"
                    and p["head"]["ref"] == "riscv64-dev"]
        if path.startswith(f"/repos/{FORK}/pulls/"):
            return self.pulls[int(path.rsplit("/", 1)[1])]
        if "/comments" in path:
            return self.comments[int(path.split("/issues/")[1].split("/")[0])]
        raise AssertionError(path)

    def write(self, method, path, value):
        self.writes.append((method, path, value))
        return {}

    def mutate(self, method, path, value):
        self.writes.append((method, path, value))
        if path.endswith("/git/refs"):
            self.branches[value["ref"].removeprefix("refs/heads/")] = value["sha"]
            return {}
        if method == "DELETE":
            del self.branches[path.rsplit("/heads/", 1)[1]]
            return {}
        if path.endswith("/comments"):
            self.comments[int(path.split("/issues/")[1].split("/")[0])].append(value)
            return {}
        if method == "POST":
            assert self.branches.get(value["head"]) == HEAD
            self.pulls[2] = {"id": 202, "number": 2, "state": "open", "body": value["body"],
                             "html_url": f"https://github.com/{FORK}/pull/2",
                             "head": {"sha": HEAD, "ref": value["head"],
                                      "repo": {"id": 1478286411}},
                             "base": {"ref": value["base"]}}
            return self.pulls[2]
        number = int(path.rsplit("/", 1)[1])
        self.pulls[number] = dict(self.pulls[number], **value)
        return self.pulls[number]


def moved_record() -> dict:
    """The migrated d2vm record: on `riscv64-dev`, with no development PR."""
    return migrated((D2VM,))["linka-cloud--d2vm/7"][0][1]


class TestTheWriteClient(unittest.TestCase):
    def test_it_never_deletes_the_two_branches_or_a_branch_of_the_project(self):
        api = dev_pr.Api(token="t")
        for name in ("riscv64-dev", "riscv64", "main", "master"):
            with self.subTest(name=name), self.assertRaises(dev_pr.DevPRError):
                api.mutate("DELETE", f"/repos/{FORK}/git/refs/heads/{name}", None)

    def test_it_creates_only_riscv64_dev_and_comments_only_on_the_old_prs(self):
        api = dev_pr.Api(token="t")
        api.comment_prs = {1}
        refused = [("POST", f"/repos/{FORK}/git/refs", {"ref": "refs/heads/main", "sha": HEAD}),
                   ("POST", f"/repos/{FORK}/git/refs", {"ref": "refs/heads/riscv64", "sha": HEAD}),
                   ("POST", f"/repos/{FORK}/git/refs", {"ref": "refs/heads/riscv64-dev",
                                                        "sha": "main"}),
                   ("POST", f"/repos/{FORK}/git/refs", {"ref": "refs/heads/riscv64-dev",
                                                        "sha": HEAD, "force": True}),
                   ("POST", f"/repos/{FORK}/issues/2/comments", {"body": "x"}),
                   ("POST", f"/repos/{FORK}/issues/12/comments", {"body": "x"})]
        for method, path, value in refused:
            with self.subTest(path=path, value=value), self.assertRaises(dev_pr.DevPRError) as raised:
                api.mutate(method, path, value)
            self.assertIn("unsupported", str(raised.exception))


class TestTheDevelopmentPr(unittest.TestCase):
    def open_pr(self, record, fork):
        with patch("dev_pr.provisioning.WriteApi", return_value=fork):
            return dev_pr.open_pr(record, HEAD, "token", api=fork)

    def test_the_old_pr_and_branches_give_way_to_riscv64_dev(self):
        record = moved_record()
        fork = Fork(record)
        done = self.open_pr(record, fork)
        self.assertEqual(fork.writes[0], ("POST", f"/repos/{FORK}/git/refs",
                                          {"ref": "refs/heads/riscv64-dev", "sha": HEAD}))
        create = next(w for w in fork.writes if w[1].endswith("/pulls"))
        self.assertEqual((create[2]["head"], create[2]["base"]), ("riscv64-dev", "main"))
        self.assertEqual(create[2]["body"], fork.body)
        self.assertEqual(fork.pulls[1]["state"], "closed")
        self.assertIn("Superseded by #2", fork.comments[1][0]["body"])
        self.assertEqual(sorted(fork.branches), ["main", "riscv64-dev"])
        self.assertEqual((done["pr_number"], done["base_ref"], done["head_sha"], done["adopted"]),
                         (2, "main", HEAD, False))
        self.assertEqual((done["branch_created"], done["superseded_prs"],
                          done["deleted_branches"], done["kept_branches"]),
                         (True, [1], sorted([OLD_DEV, OLD_BASE]), []))
        # Never a write to the base of the new PR.
        self.assertFalse(any("main" in w[1] for w in fork.writes))
        # A second call adopts the new PR and changes nothing on the old one.
        fork.writes.clear()
        again = self.open_pr(record, fork)
        self.assertEqual((again["pr_number"], again["adopted"]), (2, True))
        self.assertEqual([w for w in fork.writes if w[0] in ("POST", "DELETE")], [])
        self.assertEqual(len(fork.comments[1]), 1)

    def test_the_outcome_of_the_pass_carries_what_gave_way(self):
        """The effects pass reads `riscv64-dev`, which does not exist yet,
        names the recorded head, and its outcome takes
        `open_development_pr` with the old PR and branches in its event."""
        record = moved_record()
        fork = Fork(record)
        with patch("dev_pr.Api", return_value=fork), \
                patch("dev_pr.provisioning.WriteApi", return_value=fork):
            outcome = effects.run_one(record, effects.DEVELOPMENT_PR, reader=fork, evidence={},
                                      mint=lambda _permissions, _repositories: "token")
        self.assertEqual((outcome["status"], outcome["head"], outcome["pr_number"],
                          outcome["adopted"]), (effects.CONFIRMED, HEAD, 2, False))
        self.assertEqual(outcome["details"]["superseded_prs"], [1])
        self.assertEqual(outcome["details"]["deleted_branches"], sorted([OLD_DEV, OLD_BASE]))
        res = controller.tick(
            contributions={"c": record}, consumed={}, projects={}, policy=policy(),
            inputs=controller.Inputs(now=datetime.fromisoformat(NOW),
                                     effects={record["contribution_id"]: outcome}))
        [event] = [e for kind, e in res.staged if kind == "events"]
        self.assertEqual(event["kind"], "open_development_pr")
        self.assertEqual((event["details"]["pr_number"], event["details"]["superseded_prs"]),
                         (2, [1]))
        after = [r for kind, r in res.staged if kind == "contributions"][-1]
        self.assertEqual((engine.state_key(after), after["fork"]["pr_number"]),
                         ("development.waiting_ci", 2))

    def test_a_branch_away_from_the_recorded_head_is_kept_and_none_is_created_without_it(self):
        record = moved_record()
        fork = Fork(record)
        fork.branches[OLD_BASE] = HEAD
        done = self.open_pr(record, fork)
        self.assertEqual(done["kept_branches"], [OLD_BASE])
        self.assertIn(OLD_BASE, fork.branches)
        fork = Fork(record)
        fork.commits.discard(HEAD)
        with self.assertRaises(dev_pr.DevPRError):
            self.open_pr(record, fork)
        self.assertEqual(fork.writes, [])

    def test_a_push_to_the_old_branch_before_the_move_does_not_strand_it(self):
        """A worker run dispatched before the deploy pushed to the old
        branch after the migration: `riscv64-dev` is still created at the
        recorded head, the old PR is closed, and the old branch, which holds
        the push, is kept and reported."""
        record = moved_record()
        fork = Fork(record)
        fork.branches[OLD_DEV] = PUSHED
        fork.pulls[1]["head"]["sha"] = PUSHED
        done = self.open_pr(record, fork)
        self.assertEqual(fork.branches["riscv64-dev"], HEAD)
        self.assertEqual(fork.pulls[1]["state"], "closed")
        self.assertEqual((done["pr_number"], done["branch_created"]), (2, True))
        self.assertEqual(done["kept_branches"], [OLD_DEV])
        self.assertEqual(fork.branches[OLD_DEV], PUSHED)
        self.assertNotIn(OLD_BASE, fork.branches)


if __name__ == "__main__":
    unittest.main()
