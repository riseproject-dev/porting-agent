# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The one-shot migration ``migrations/remove_operations.py``: what the
pipeline that made each remote effect through an operation left in the state
is rewritten for the controller that makes the calls itself, in one commit
that also removes the migration and this test."""
import json
import tempfile
import unittest
from pathlib import Path

import engine
import migrate
import state
import state_commit
from common import canonical_json
from tests.helpers import NOW, commit_files, contribution, git, init_repo, policy

ROOT = Path(__file__).resolve().parents[1]
PATH = "migrations/remove_operations.py"
TEST = "tests/test_migration_remove_operations.py"
FIXTURE = "tests/fixtures/live-branch-records/closeio--ciso8601--1.json"
OPEN = policy(read_only=False)
migration = migrate.load(ROOT, PATH)


def operation(status, cid, kind="dev_pr_create", number=1):
    return {"schema_version": 1, "operation_id": f"op-{number:024d}", "contribution_id": cid,
            "revision": 0, "kind": kind, "policy_version": "1", "target": {}, "status": status,
            "created_at": "2026-11-01T00:00:00+00:00", "updated_at": "2026-11-01T00:00:00+00:00"}


def operation_path(op):
    return f".state/operations/{op['operation_id']}.json"


class TestClosed(unittest.TestCase):
    def test_every_open_operation_is_closed_as_failed(self):
        for status in ("planned", "applying", "uncertain"):
            for kind in ("dev_pr_create", "ci_rerun", "upstream_branch", "submission_comment"):
                with self.subTest(status=status, kind=kind):
                    op = operation(status, "example/proj/1", kind)
                    done = migration.closed(op, NOW)
                    self.assertEqual(done, dict(op, status="failed", updated_at=NOW))

    def test_a_closed_operation_is_left(self):
        for status in ("confirmed", "failed", "not_launched"):
            self.assertIsNone(migration.closed(operation(status, "example/proj/1"), NOW))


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

    def commit(self, records, operations=()):
        files = {PATH: (ROOT / PATH).read_text(), TEST: (ROOT / TEST).read_text()}
        for record in records:
            files[state.record_path("contributions", record)] = canonical_json(record)
        for op in operations:
            files[operation_path(op)] = canonical_json(op)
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

    def test_an_open_operation_is_closed_and_its_record_released(self):
        for status in ("planned", "applying", "uncertain"):
            with self.subTest(status=status):
                self.setUp()
                rec = contribution(activity="fix_needed")
                cid = rec["contribution_id"]
                op = operation(status, cid)
                done = operation("confirmed", cid, "ci_rerun", number=2)
                rec["active_operation_id"] = op["operation_id"]
                base = self.commit([rec], [op, done])
                self.assertTrue(migrate.pending(self.repo, OPEN))
                changed = migrate.run(self.repo, OPEN, now=NOW)
                record_path = state.record_path("contributions", rec)
                self.assertEqual(changed[-2:], [PATH, TEST])
                self.assertIn(record_path, changed)
                self.assertIn(operation_path(op), changed)
                self.assertNotIn(operation_path(done), changed)
                new = self.read(record_path)
                self.assertNotIn("active_operation_id", new)
                self.assertEqual((engine.state_key(new), new["revision"]),
                                 ("development.fix_needed", rec["revision"]))
                self.assertEqual(self.read(operation_path(op)),
                                 dict(op, status="failed", updated_at=NOW))
                self.assertEqual(self.read(operation_path(done)), done)
                [event] = state.contribution_events(self.repo, cid)
                self.assertEqual((event["kind"], event["cause"],
                                  event["details"]["closed_operations"]),
                                 ("record_fields_migrated",
                                  {"type": "migration", "id": "remove-operations"},
                                  [op["operation_id"]]))
                self.assertIn("active_operation_id", event["details"]["removed"])
                # One commit: the state written and the migration removed.
                sha = self.publish()
                self.assertEqual(git(self.remote, "rev-parse", f"{sha}^"), base)
                names = git(self.remote, "diff-tree", "-r", "--name-status", "--no-commit-id",
                            base, sha).splitlines()
                for line in (f"D\t{PATH}", f"D\t{TEST}", f"M\t{record_path}",
                             f"M\t{operation_path(op)}"):
                    self.assertIn(line, names)
                # No later run finds the migration, and the state awaits none.
                git(self.repo, "fetch", "-q", "origin", "main")
                git(self.repo, "reset", "-q", "--hard", sha)
                self.assertFalse(migrate.pending(self.repo, OPEN))
                self.tearDown()

    def test_a_record_that_names_no_operation_loses_the_field(self):
        rec = dict(contribution(activity="fix_needed"), active_operation_id=None)
        self.commit([rec])
        migrate.run(self.repo, OPEN, now=NOW)
        new = self.read(state.record_path("contributions", rec))
        self.assertNotIn("active_operation_id", new)
        [event] = state.contribution_events(self.repo, rec["contribution_id"])
        self.assertEqual(event["details"]["closed_operations"], [])
        self.publish()

    def test_a_state_with_nothing_to_rewrite_only_loses_the_migration(self):
        rec = contribution(activity="fix_needed")
        rec.pop("active_operation_id", None)
        done = operation("confirmed", rec["contribution_id"])
        base = self.commit([rec], [done])
        self.assertEqual(migrate.run(self.repo, OPEN, now=NOW), [PATH, TEST])
        self.assertEqual(self.read(operation_path(done)), done)
        self.assertEqual(state.contribution_events(self.repo, rec["contribution_id"]), [])
        sha = state_commit.publish(self.repo, remote="origin", branch="main",
                                   records_for=lambda tip: {}, message="migrate", policy=OPEN,
                                   removed=state_commit.removed_migrations(self.repo))
        self.assertEqual(sorted(git(self.remote, "diff-tree", "-r", "--name-only",
                                    "--no-commit-id", base, sha).splitlines()), [PATH, TEST])

    def test_a_record_of_the_stored_ledger_is_migrated(self):
        """A record as the earlier pipeline committed it."""
        rec = json.loads((ROOT / FIXTURE).read_text())
        self.assertIn("active_operation_id", rec)
        self.commit([rec])
        changed = migrate.run(self.repo, OPEN, now=NOW)
        self.assertEqual(changed[-2:], [PATH, TEST])
        new = self.read(state.record_path("contributions", rec))
        self.assertNotIn("active_operation_id", new)
        self.assertEqual(engine.state_key(new), engine.state_key(rec))
        # No operation holds the URL of the package: the request is kept.
        self.assertEqual(new["handoff_request"], rec["handoff_request"])
        self.publish()
        git(self.repo, "fetch", "-q", "origin", "main")
        git(self.repo, "reset", "-q", "--hard", "origin/main")
        self.assertFalse(migrate.pending(self.repo, OPEN))

    def test_the_request_gets_the_url_of_the_package_its_operation_posted(self):
        """The reminders link the submission package from the record."""
        rec = json.loads((ROOT / FIXTURE).read_text())
        rec.pop("active_operation_id")
        url = "https://github.com/example/control/issues/1#issuecomment-7"
        op = dict(operation("confirmed", rec["contribution_id"], "submission_comment"),
                  operation_id=rec["handoff_request"]["command_id"],
                  external_ids={"comment_id": 7, "comment_url": url})
        self.commit([rec], [op])
        changed = migrate.run(self.repo, OPEN, now=NOW)
        self.assertNotIn(operation_path(op), changed)
        new = self.read(state.record_path("contributions", rec))
        self.assertEqual(new["handoff_request"], dict(rec["handoff_request"], comment_url=url))
        self.publish()
        # A request that holds the URL is not rewritten again.
        self.assertIsNone(migration.package_url(new, {op["operation_id"]: url}))


if __name__ == "__main__":
    unittest.main()
