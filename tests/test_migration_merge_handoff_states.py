# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The one-shot migration ``migrations/merge_handoff_states.py``: a record in
one of the five states the submission no longer has is moved to
`handoff.preparing`, in one commit that also removes the migration and this
test."""
import copy
import json
import tempfile
import unittest
from pathlib import Path

import engine
import lifecycle
import migrate
import state
import state_commit
from common import canonical_json
from tests.helpers import NOW, commit_files, contribution, git, init_repo, policy

ROOT = Path(__file__).resolve().parents[1]
PATH = "migrations/merge_handoff_states.py"
TEST = "tests/test_migration_merge_handoff_states.py"
OPEN = policy(read_only=False)
migration = migrate.load(ROOT, PATH)
SHA = "c" * 40
TASK = {"dedupe_key": "example--proj/12@0:submission_rewrite", "task": "submission_rewrite",
        "revision": 0, "attempt": 1, "requested_at": NOW, "deadline_at": NOW, "generation": 0,
        "launched_at": None, "reason_ids": [], "feedback_evidence_ids": []}
# Each removed state, what a record in it holds of the submission, and the
# step that is due after the migration.
CASES = {
    "review_due": ({}, lifecycle.STEP_REWRITE),
    "agent_running": ({"active_task": TASK}, lifecycle.STEP_REWRITE),
    "building_upstream_branch": ({"submission_rewrite_id": "rewrite-1"},
                                 lifecycle.STEP_UPSTREAM_BRANCH),
    "waiting_ci": ({"submission_rewrite_id": "rewrite-1", "clean_head_sha": SHA,
                    "clean_head_ci_since": NOW}, lifecycle.STEP_TESTS),
    # The tests passed, which the record did not hold: they are read again.
    "preparing_submission": ({"submission_rewrite_id": "rewrite-1", "clean_head_sha": SHA,
                              "clean_head_ci_since": NOW}, lifecycle.STEP_TESTS),
}


def old(activity, **over):
    """A record as the pipeline of the five states committed it."""
    record = contribution(phase="handoff", activity="preparing")
    record.pop("clean_head_ci_evidence_id", None)
    record.update(activity=activity, **over)
    return record


class TestMoved(unittest.TestCase):
    def test_the_five_states_are_the_ones_the_table_lost(self):
        self.assertEqual({lifecycle.HISTORIC_NAMES[name] for name in migration.MERGED},
                         {lifecycle.SUBMISSION_PREPARING})
        for name in migration.MERGED:
            self.assertNotIn(name, lifecycle.LIFECYCLE)

    def test_each_state_goes_to_the_step_its_fields_name(self):
        for activity, (fields, step) in CASES.items():
            with self.subTest(activity=activity):
                record = old(activity, **copy.deepcopy(fields))
                new, added, removed = migration.moved(record)
                self.assertEqual(engine.state_key(new), lifecycle.SUBMISSION_PREPARING)
                self.assertEqual(lifecycle.submission_step(new), step)
                self.assertIsNone(engine.state_problem(new))
                # Nothing else of the record changes.
                self.assertEqual((added, removed), ([], []))
                self.assertEqual({k: v for k, v in new.items() if k != "activity"},
                                 {k: v for k, v in record.items() if k != "activity"})

    def test_a_record_in_any_other_state_is_left(self):
        for key in lifecycle.LIFECYCLE:
            phase, activity = key.split(".")
            self.assertIsNone(migration.moved(contribution(phase=phase, activity=activity)), key)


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

    def test_a_record_in_a_removed_state_is_moved_in_the_commit_that_removes_the_migration(self):
        for activity, (fields, step) in CASES.items():
            with self.subTest(activity=activity):
                self.setUp()
                rec = old(activity, **copy.deepcopy(fields))
                cid = rec["contribution_id"]
                base = self.commit([rec])
                self.assertTrue(migrate.pending(self.repo, OPEN))
                changed = migrate.run(self.repo, OPEN, now=NOW)
                record_path = state.record_path("contributions", rec)
                self.assertEqual(changed[-2:], [PATH, TEST])
                self.assertIn(record_path, changed)
                new = self.read(record_path)
                self.assertEqual((engine.state_key(new), new["revision"]),
                                 (lifecycle.SUBMISSION_PREPARING, rec["revision"]))
                for name in ("active_task", *lifecycle.SUBMISSION_PROGRESS[:2]):
                    self.assertEqual(new.get(name), rec.get(name), name)
                [event] = state.contribution_events(self.repo, cid)
                self.assertEqual((event["kind"], event["cause"], event["details"]),
                                 ("record_fields_migrated",
                                  {"type": "migration", "id": "merge-handoff-states"},
                                  {"from_state": f"handoff.{activity}",
                                   "to_state": lifecycle.SUBMISSION_PREPARING,
                                   "added": [], "removed": [], "step": step}))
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
                self.tearDown()

    def test_a_state_with_no_such_record_only_loses_the_migration(self):
        rec = contribution(activity="fix_needed")
        base = self.commit([rec])
        self.assertEqual(migrate.run(self.repo, OPEN, now=NOW), [PATH, TEST])
        self.assertEqual(state.contribution_events(self.repo, rec["contribution_id"]), [])
        sha = state_commit.publish(self.repo, remote="origin", branch="main",
                                   records_for=lambda tip: {}, message="migrate", policy=OPEN,
                                   removed=state_commit.removed_migrations(self.repo))
        self.assertEqual(sorted(git(self.remote, "diff-tree", "-r", "--name-only",
                                    "--no-commit-id", base, sha).splitlines()), [PATH, TEST])


if __name__ == "__main__":
    unittest.main()
