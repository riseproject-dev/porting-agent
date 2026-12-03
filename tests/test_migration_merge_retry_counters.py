# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The one-shot migration ``migrations/merge_retry_counters.py``: the budget
of a record that holds the earlier counters is rewritten to the four that
remain, in one commit that also removes the migration and this test."""
import copy
import json
import tempfile
import unittest
from pathlib import Path

import engine
import lifecycle
import migrate
import schemas
import state
import state_commit
from common import canonical_json
from tests.helpers import NOW, commit_files, contribution, git, holding_task, init_repo, policy

ROOT = Path(__file__).resolve().parents[1]
PATH = "migrations/merge_retry_counters.py"
TEST = "tests/test_migration_merge_retry_counters.py"
OPEN = policy(read_only=False)
SHA = "a" * 40
SINCE = "2026-11-18T10:00:00+00:00"
AT = "2026-11-18T10:40:00+00:00"
migration = migrate.load(ROOT, PATH)


def earlier(rec, **budget):
    """``rec`` with the budget of the earlier shape, and ``budget`` in it."""
    old = copy.deepcopy(rec)
    head = (old.get("fork") or {}).get("head_sha")
    old["budget"] = {"policy_id": old["budget"]["policy_id"],
                     "attempts_used": old["budget"]["attempts_used"],
                     "no_progress_streak": 0, "clusters": {}, "planning_attempts": 0,
                     "reruns": {"head_sha": head, "flaky": 0, "interrupted": 0},
                     "spent_estimate_usd_cents": 0, **budget}
    return old


def waiting(rec, kind, counter):
    return dict(rec, activity="waiting_human", active_task=None,
                pending_human_action={"kind": kind, "requested_at": NOW, "reminded_at": None,
                                      "escalated_at": None, "counter": counter})


class TestMergedBudget(unittest.TestCase):
    """What each of the four counters holds after the migration."""

    def merged(self, rec):
        new, _added, _removed = engine.with_defaults(rec)
        self.assertEqual(schemas.errors("contribution", new), [])
        return new

    def test_failed_tasks_is_the_largest_streak_it_replaces(self):
        for budget, expected in (
                ({}, 0),
                ({"no_progress_streak": 2}, 2),
                ({"planning_attempts": 3, "no_progress_streak": 1}, 3),
                ({"clusters": {"build": 1, "test": 2}}, 2),
                ({"no_progress_streak": 1, "clusters": {"build": 4}, "planning_attempts": 2}, 4)):
            with self.subTest(budget=budget):
                new = self.merged(earlier(contribution(activity="fix_needed"), **budget))
                self.assertEqual(new["budget"]["failed_tasks"], expected)
                for name in ("no_progress_streak", "planning_attempts", "clusters"):
                    self.assertNotIn(name, new["budget"])

    def test_failed_tasks_counts_the_attempts_of_the_requested_task(self):
        rec, _task = holding_task(contribution(activity="fix_needed"))
        rec["active_task"]["attempt"] = 3
        self.assertEqual(self.merged(earlier(rec))["budget"]["failed_tasks"], 2)
        self.assertEqual(
            self.merged(earlier(rec, no_progress_streak=5))["budget"]["failed_tasks"], 5)

    def test_test_reruns_is_the_sum_of_the_two_rerun_counts_of_the_head(self):
        rec = contribution(activity="waiting_ci")
        head = rec["fork"]["head_sha"]
        new = self.merged(earlier(rec, reruns={"head_sha": head, "flaky": 1, "interrupted": 2}))
        self.assertEqual(new["budget"]["reruns"], {"head_sha": head, "count": 3})
        ctx = engine.Context(new, engine.state_key(new), OPEN, NOW)
        self.assertEqual(engine.budget_count("test_reruns", ctx), 3)
        # Counts recorded for another head stay counts of another head.
        other = self.merged(earlier(rec, reruns={"head_sha": SHA, "flaky": 1, "interrupted": 1}))
        self.assertEqual(other["budget"]["reruns"], {"head_sha": SHA, "count": 2})
        ctx = engine.Context(other, engine.state_key(other), OPEN, NOW)
        self.assertEqual(engine.budget_count("test_reruns", ctx), 0 if head != SHA else 2)

    def test_github_failures_is_the_count_of_failed_reads(self):
        rec = earlier(contribution(activity="fix_needed"), source_unavailable=2,
                      source_unavailable_since=SINCE, source_unavailable_at=AT,
                      source_unavailable_repository=1, fork_provisioning=2, github_calls=3)
        new = self.merged(rec)
        self.assertEqual(new["budget"]["github_failures"],
                         {"count": 2, "since": SINCE, "at": AT, "reads": 2, "repository": 1})
        for name in ("source_unavailable", "source_unavailable_since", "source_unavailable_at",
                     "source_unavailable_repository", "fork_provisioning", "github_calls"):
            self.assertNotIn(name, new["budget"])

    def test_failed_calls_alone_start_from_zero(self):
        new = self.merged(earlier(contribution(activity="fix_needed"), fork_provisioning=2,
                                  github_calls=3))
        self.assertEqual(new["budget"]["github_failures"], lifecycle.fresh_github_failures())

    def test_the_wait_names_the_counter_that_replaced_its_own(self):
        for old, new in (("task_recovery", "failed_tasks"), ("planning_attempts", "failed_tasks"),
                         ("no_progress", "failed_tasks"),
                         ("repair_attempts_cluster", "failed_tasks"),
                         ("flaky_reruns", "test_reruns"), ("interrupted_reruns", "test_reruns"),
                         ("source_reads", "github_failures"),
                         ("fork_provisioning", "github_failures"),
                         ("github_calls", "github_failures"), ("task_total", "task_total"),
                         (None, None)):
            with self.subTest(counter=old):
                rec = dict(earlier(contribution(activity="fix_needed")), activity="waiting_human",
                           pending_human_action={"kind": "task_failed", "requested_at": NOW,
                                                 "reminded_at": None, "escalated_at": None,
                                                 "counter": old})
                out, _added, _removed = engine.with_defaults(rec)
                self.assertEqual(out["pending_human_action"]["counter"], new)
                self.assertEqual(out["pending_human_action"]["kind"], "task_failed")

    def test_a_record_of_the_current_shape_is_not_selected(self):
        rec = contribution(activity="fix_needed")
        self.assertFalse(migration.earlier_shape(rec))
        self.assertTrue(migration.earlier_shape(earlier(rec)))
        named = waiting(rec, "ci_interrupted", "interrupted_reruns")
        self.assertTrue(migration.earlier_shape(named))
        self.assertFalse(migration.earlier_shape(waiting(rec, "ci_interrupted", "test_reruns")))


class TestMigration(unittest.TestCase):
    """The run of the migration job, in a checkout."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.remote = Path(self.tmp.name) / "remote.git"
        git(Path(self.tmp.name), "init", "-q", "--bare", "-b", "main", str(self.remote))
        self.repo = init_repo(Path(self.tmp.name) / "control")
        git(self.repo, "remote", "add", "origin", str(self.remote))
        git(self.repo, "config", "user.name", "T")
        git(self.repo, "config", "user.email", "t@example.com")

    def tearDown(self):
        self.tmp.cleanup()

    def commit(self, records):
        files = {PATH: (ROOT / PATH).read_text(), TEST: (ROOT / TEST).read_text()}
        for record in records:
            files[state.record_path("contributions", record)] = canonical_json(record)
        base = commit_files(self.repo, files)
        git(self.repo, "push", "-q", "origin", "HEAD:refs/heads/main")
        return base

    def read(self, path):
        return json.loads((self.repo / path).read_text())

    def publish(self):
        records = state_commit.records_from_checkout(self.repo, "HEAD")
        removed = state_commit.removed_migrations(self.repo)
        self.assertEqual(removed, (PATH, TEST))
        return state_commit.publish(self.repo, remote="origin", branch="main",
                                    records_for=lambda tip: records, message="migrate",
                                    policy=OPEN, removed=removed)

    def test_a_record_of_the_earlier_shape_is_rewritten_once(self):
        rec = contribution(activity="waiting_ci")
        head = rec["fork"]["head_sha"]
        old = waiting(earlier(rec, no_progress_streak=1, clusters={"build riscv64": 2},
                              reruns={"head_sha": head, "flaky": 1, "interrupted": 2}),
                      "ci_interrupted", "interrupted_reruns")
        base = self.commit([old])
        self.assertTrue(migrate.pending(self.repo, OPEN))
        changed = migrate.run(self.repo, OPEN, now=NOW)
        record_path = state.record_path("contributions", old)
        self.assertEqual(changed[-2:], [PATH, TEST])
        self.assertIn(record_path, changed)
        new = self.read(record_path)
        self.assertEqual(new["budget"],
                         {"policy_id": old["budget"]["policy_id"],
                          "attempts_used": old["budget"]["attempts_used"], "failed_tasks": 2,
                          "reruns": {"head_sha": head, "count": 3},
                          "github_failures": lifecycle.fresh_github_failures(),
                          "spent_estimate_usd_cents": 0})
        self.assertEqual(new["pending_human_action"],
                         dict(old["pending_human_action"], counter="test_reruns"))
        self.assertEqual((engine.state_key(new), new["revision"]),
                         (engine.state_key(old), old["revision"]))
        [event] = state.contribution_events(self.repo, old["contribution_id"])
        self.assertEqual((event["kind"], event["cause"]),
                         ("record_fields_migrated",
                          {"type": "migration", "id": "merge-retry-counters"}))
        self.assertEqual(event["details"]["counters"],
                         {"task_total": old["budget"]["attempts_used"], "failed_tasks": 2,
                          "test_reruns": 3, "github_failures": 0})
        self.assertEqual(event["details"]["pending_counter"], "test_reruns")
        # The resume of the wait starts the counter the wait now names.
        resumed = engine.try_apply_transition(
            new, "resume_ci", policy=OPEN, now=NOW,
            command=engine.Command("resume", {"revision": str(new["revision"])}))
        self.assertIsInstance(resumed, engine.Applied)
        self.assertEqual(resumed.restarted, {"counter": "test_reruns", "count": 3})
        self.assertEqual(resumed.record["budget"]["reruns"], {"head_sha": head, "count": 0})
        self.assertEqual(resumed.record["budget"]["failed_tasks"], 2)
        # One commit: the state written and the migration removed.
        sha = self.publish()
        self.assertEqual(git(self.remote, "rev-parse", f"{sha}^"), base)
        names = git(self.remote, "diff-tree", "-r", "--name-status", "--no-commit-id",
                    base, sha).splitlines()
        for line in (f"D\t{PATH}", f"D\t{TEST}", f"M\t{record_path}"):
            self.assertIn(line, names)
        # No later run finds the migration, and the state awaits none.
        git(self.repo, "fetch", "-q", "origin", "main")
        git(self.repo, "reset", "-q", "--hard", sha)
        self.assertFalse(migrate.pending(self.repo, OPEN))

    def test_a_state_of_the_current_shape_only_loses_the_migration(self):
        rec = contribution(activity="fix_needed")
        base = self.commit([rec])
        self.assertEqual(migrate.run(self.repo, OPEN, now=NOW), [PATH, TEST])
        self.assertEqual(self.read(state.record_path("contributions", rec)), rec)
        self.assertEqual(state.contribution_events(self.repo, rec["contribution_id"]), [])
        sha = state_commit.publish(self.repo, remote="origin", branch="main",
                                   records_for=lambda tip: {}, message="migrate", policy=OPEN,
                                   removed=state_commit.removed_migrations(self.repo))
        self.assertEqual(sorted(git(self.remote, "diff-tree", "-r", "--name-only",
                                    "--no-commit-id", base, sha).splitlines()), [PATH, TEST])

    def test_the_records_of_the_stored_ledger_are_migrated(self):
        """The records as the earlier pipeline committed them."""
        fixtures = sorted((ROOT / "tests/fixtures/live-branch-records").glob("*.json"))
        records = [json.loads(path.read_text()) for path in fixtures]
        self.assertTrue(records)
        self.commit(records)
        migrate.run(self.repo, OPEN, now=NOW)
        for rec in records:
            new = self.read(state.record_path("contributions", rec))
            self.assertEqual(set(new["budget"]),
                             {"policy_id", "attempts_used", "failed_tasks", "reruns",
                              "github_failures", "spent_estimate_usd_cents"})
            self.assertEqual(engine.state_key(new), engine.state_key(rec))
            self.assertFalse(migration.earlier_shape(new))


if __name__ == "__main__":
    unittest.main()
