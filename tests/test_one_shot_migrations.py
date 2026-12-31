# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""A one-shot migration runs once: the migration job removes its file, and
its test, in the one commit that publishes the state it wrote."""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from pipeline import collect, migrate, state, state_commit, tick
from pipeline.common import canonical_json, load_policy
from pipeline.options import TickOptions
from tests.helpers import commit_files, contribution, git, init_repo, policy

# A one-shot migration that parks nothing and pauses every record.
MIGRATION = '''
import json
from pipeline import state


def migrate(root, policy, *, now, run=None):
    store = state.StateStore(root, policy, run=run)
    for rel, record in state._read_kind(root, "contributions"):
        if not record["paused"]:
            store.stage("contributions", dict(record, paused=True, paused_at=now,
                                              paused_reason="one-shot", updated_at=now))
    return store.write_staged()
'''
# One that has nothing to rewrite.
NOTHING = "def migrate(root, policy, *, now, run=None):\n    return []\n"


class TestOneShotMigrations(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.remote = Path(self.tmp.name) / "remote.git"
        git(Path(self.tmp.name), "init", "-q", "--bare", "-b", "main", str(self.remote))
        self.repo = init_repo(Path(self.tmp.name) / "control")
        git(self.repo, "remote", "add", "origin", str(self.remote))
        # Without APP_SLUG the migration commit takes git's configured identity.
        git(self.repo, "config", "user.name", "T")
        git(self.repo, "config", "user.email", "t@example.com")
        self.p = policy(read_only=False)
        # A read-only policy leaves the process in a dry run.
        self.addCleanup(collect.configure)
        self.rec = contribution()
        self.path = state.record_path("contributions", self.rec)
        self.now = self.rec["created_at"]

    def tearDown(self):
        self.tmp.cleanup()

    def commit(self, files):
        base = commit_files(self.repo, {self.path: canonical_json(self.rec), "keep.py": "x\n",
                                        "tests/test_keep.py": "x\n", **files})
        git(self.repo, "push", "-q", "origin", "HEAD:refs/heads/main")
        return base

    def publish(self, removed):
        records = state_commit.records_from_checkout(self.repo, "HEAD")
        sha = state_commit.build(self.repo, git(self.repo, "rev-parse", "HEAD"), records,
                                 "migrate", removed)
        return state_commit.push(self.repo, sha, self.p)

    def test_the_state_and_the_removal_are_one_commit(self):
        base = self.commit({"migrations/pause_all.py": MIGRATION,
                            "tests/test_migration_pause_all.py": "x\n"})
        self.assertEqual(migrate.one_shot(self.repo), ["migrations/pause_all.py"])
        self.assertTrue(migrate.pending(self.repo, self.p))
        # Nothing reconciles a state that awaits a one-shot migration.
        args = TickOptions(root=str(self.repo), report=str(self.repo / "report.json"))
        self.assertEqual(tick.run(args), 1)
        changed = migrate.run(self.repo, self.p, now=self.now)
        self.assertEqual(changed, [self.path, "migrations/pause_all.py",
                                   "tests/test_migration_pause_all.py"])
        self.assertFalse((self.repo / "migrations/pause_all.py").exists())
        self.assertFalse((self.repo / "tests/test_migration_pause_all.py").exists())
        removed = state_commit.removed_migrations(self.repo)
        self.assertEqual(removed, ("migrations/pause_all.py", "tests/test_migration_pause_all.py"))
        sha = self.publish(removed)
        # One commit on the tip: the record rewritten, the migration gone.
        self.assertEqual(git(self.remote, "rev-parse", "main"), sha)
        self.assertEqual(git(self.remote, "rev-parse", f"{sha}^"), base)
        self.assertEqual(
            sorted(git(self.remote, "diff-tree", "-r", "--name-status", "--no-commit-id",
                       base, sha).splitlines()),
            sorted([f"M\t{self.path}", "D\tmigrations/pause_all.py",
                    "D\ttests/test_migration_pause_all.py"]))
        # The run that follows finds no migration to run.
        git(self.repo, "fetch", "-q", "origin", "main")
        git(self.repo, "reset", "-q", "--hard", sha)
        self.assertEqual(migrate.one_shot(self.repo), [])
        self.assertFalse(migrate.pending(self.repo, self.p))
        self.assertEqual(migrate.run(self.repo, self.p, now=self.now), [])

    def test_a_migration_commit_is_replayed_on_a_main_that_moved(self):
        base = self.commit({"migrations/pause_all.py": MIGRATION,
                            "tests/test_migration_pause_all.py": "x\n"})
        other = Path(self.tmp.name) / "other"
        git(Path(self.tmp.name), "clone", "-q", str(self.remote), str(other))
        tip = commit_files(other, {"docs/x.md": "y\n"})
        git(other, "push", "-q", "origin", "HEAD:main")
        migrate.run(self.repo, self.p, now=self.now)
        sha = self.publish(state_commit.removed_migrations(self.repo))
        self.assertEqual(git(self.remote, "rev-parse", f"{sha}^"), tip)
        self.assertEqual(
            sorted(git(self.remote, "diff-tree", "-r", "--name-status", "--no-commit-id",
                       tip, sha).splitlines()),
            sorted([f"M\t{self.path}", "D\tmigrations/pause_all.py",
                    "D\ttests/test_migration_pause_all.py"]))
        self.assertNotEqual(tip, base)

    def test_the_migrate_command_commits_the_state_and_the_removal_in_the_checkout(self):
        base = self.commit({"migrations/pause_all.py": MIGRATION,
                            "tests/test_migration_pause_all.py": "x\n"})
        out = self.repo / "migration.json"
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(migrate.command(self.repo, self.p, report=str(out), environ={}), 0)
        result = json.loads(out.read_text())
        self.assertTrue(result["migrated"])
        sha = result["state_commit"]
        # One commit on top of HEAD, in the checkout: nothing is pushed.
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), sha)
        self.assertEqual(git(self.repo, "rev-parse", f"{sha}^"), base)
        self.assertEqual(git(self.remote, "rev-parse", "main"), base)
        self.assertEqual(
            sorted(git(self.repo, "diff-tree", "-r", "--name-status", "--no-commit-id",
                       base, sha).splitlines()),
            sorted([f"M\t{self.path}", "D\tmigrations/pause_all.py",
                    "D\ttests/test_migration_pause_all.py"]))
        self.assertEqual(git(self.repo, "status", "--porcelain", "--untracked-files=no"), "")
        # The run that follows has nothing to migrate.
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(migrate.command(self.repo, self.p, report=str(out), environ={}), 0)
        self.assertEqual(json.loads(out.read_text()),
                         {"migrated": False, "paths": [], "state_commit": None})

    def test_the_migrate_command_pushes_with_push_and_commits_nothing_when_read_only(self):
        self.commit({"migrations/nothing.py": NOTHING})
        out = self.repo / "migration.json"
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(migrate.command(self.repo, self.p, report=str(out), push=True,
                                             environ={}), 0)
        result = json.loads(out.read_text())
        self.assertTrue(result["pushed"])
        self.assertEqual(git(self.remote, "rev-parse", "main"), result["state_commit"])
        self.commit({"migrations/nothing.py": NOTHING})
        head = git(self.repo, "rev-parse", "HEAD")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(migrate.command(self.repo, policy(read_only=True), report=str(out),
                                             environ={}), 0)
        result = json.loads(out.read_text())
        self.assertEqual((result["migrated"], result["state_commit"]), (True, None))
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), head)

    def test_a_migration_that_wrote_nothing_is_removed_all_the_same(self):
        base = self.commit({"migrations/nothing.py": NOTHING})
        self.assertEqual(migrate.run(self.repo, self.p, now=self.now), ["migrations/nothing.py"])
        sha = self.publish(state_commit.removed_migrations(self.repo))
        self.assertEqual(git(self.remote, "diff-tree", "-r", "--name-status", "--no-commit-id",
                             base, sha), "D\tmigrations/nothing.py")

    def test_the_commit_removes_nothing_but_the_migrations_that_ran(self):
        base = self.commit({"migrations/nothing.py": NOTHING})
        migrate.run(self.repo, self.p, now=self.now)
        # A file that is not a one-shot migration is never removed.
        for path in ("keep.py", "tests/test_keep.py", ".github/workflows/a.yml",
                     "migrations/README.md", self.path):
            with self.subTest(path=path), self.assertRaisesRegex(state_commit.PublishError,
                                                                 "refusing to remove"):
                state_commit.build(self.repo, base, {}, "m", removed=(path,))
        # A removal the publisher was not told of is no state commit.
        commit = state_commit.build(self.repo, base, {}, "m", removed=("migrations/nothing.py",))
        self.assertEqual(state.validate_state_diff(self.repo, base, commit, self.p).problems,
                         ["migrations/nothing.py: outside .state/"])
        self.assertTrue(state.validate_state_diff(self.repo, base, commit, self.p,
                                                  ("migrations/nothing.py",)).ok)
        # A migration that is rewritten instead of removed is refused.
        edited = commit_files(self.repo, {"migrations/nothing.py": "x\n"})
        self.assertFalse(state.validate_state_diff(self.repo, base, edited, self.p,
                                                   ("migrations/nothing.py",)).ok)
        # Only removed files are named, and only by the migration job.
        git(self.repo, "reset", "-q", "--hard", base)
        (self.repo / "keep.py").unlink()
        self.assertEqual(state_commit.removed_migrations(self.repo), ())

    def test_only_a_migration_commit_rewrites_a_file_of_the_history(self):
        """`.state/operations/` is kept as history: nothing writes it but a
        one-shot migration, in the commit that removes it."""
        old = ".state/operations/op-000000000000000000000001.json"
        base = self.commit({"migrations/nothing.py": NOTHING, old: '{"status": "planned"}\n'})
        closed = {old: '{"status": "failed"}\n'}
        removal = {"migrations/nothing.py": None}
        problems = lambda files, removed=(): state.validate_state_diff(  # noqa: E731
            self.repo, base, commit_files(self.repo, files), self.p, removed).problems
        self.assertEqual(problems({**closed, **removal}, ("migrations/nothing.py",)), [])
        git(self.repo, "reset", "-q", "--hard", base)
        # Not by a commit that is no migration, nor by one that keeps the file.
        [problem] = problems(closed)
        self.assertIn("not under an allowed", problem)
        git(self.repo, "reset", "-q", "--hard", base)
        self.assertEqual(problems(closed, ("migrations/nothing.py",)),
                         [f"{old}: rewritten without the removal of its migration"])
        git(self.repo, "reset", "-q", "--hard", base)
        # A new file, a deletion, and content that is no JSON object are refused.
        new = ".state/operations/op-000000000000000000000002.json"
        for files in ({new: "{}\n"}, {old: None}, {old: "[]\n"}, {old: "no json\n"}):
            with self.subTest(files=files):
                self.assertTrue(problems({**files, **removal}, ("migrations/nothing.py",)))
                git(self.repo, "reset", "-q", "--hard", base)

    def test_only_a_migration_commit_deletes_the_files_of_a_retired_kind(self):
        retired = ".state/projects/example--proj.json"
        delete = ("from pathlib import Path\n\n\ndef migrate(root, policy, *, now, run=None):\n"
                  f"    (Path(root) / {retired!r}).unlink()\n"
                  f"    return [{retired!r}]\n")
        base = self.commit({retired: "{}\n", "migrations/retire.py": delete})
        self.assertEqual(migrate.run(self.repo, self.p, now=self.now),
                         [retired, "migrations/retire.py"])
        # A tick commit never deletes state.
        with self.assertRaisesRegex(state_commit.PublishError, "deletions"):
            state_commit.records_from_checkout(self.repo, "HEAD")
        self.assertEqual(state_commit.records_from_checkout(self.repo, "HEAD", retired=True), {})
        removed = (state_commit.removed_migrations(self.repo)
                   + state_commit.retired_from_checkout(self.repo))
        self.assertEqual(removed, ("migrations/retire.py", retired))
        # A deletion the publisher was not told of is refused.
        commit = state_commit.build(self.repo, base, {}, "m", removed=removed)
        self.assertIn(f"{retired}: deletion is not permitted", state.validate_state_diff(
            self.repo, base, commit, self.p, ("migrations/retire.py",)).problems)
        sha = state_commit.push(self.repo, state_commit.build(
            self.repo, base, {}, "migrate", removed=removed), self.p)
        self.assertEqual(
            sorted(git(self.remote, "diff-tree", "-r", "--name-status", "--no-commit-id",
                       base, sha).splitlines()),
            sorted([f"D\t{retired}", "D\tmigrations/retire.py"]))
        # The file of a kind the state has is never deleted.
        with self.assertRaisesRegex(state_commit.PublishError, "refusing to remove"):
            state_commit.build(self.repo, base, {}, "m", removed=(self.path,))

    def test_a_file_that_is_not_a_migration_stops_the_job(self):
        self.commit({"migrations/Not-A-Name.py": NOTHING})
        with self.assertRaisesRegex(state.StateError, "not the name of a one-shot migration"):
            migrate.run(self.repo, self.p, now=self.now)
        self.assertTrue((self.repo / "migrations/Not-A-Name.py").exists())
        git(self.repo, "mv", "migrations/Not-A-Name.py", "migrations/empty.py")
        (self.repo / "migrations/empty.py").write_text("x = 1\n")
        with self.assertRaisesRegex(state.StateError, "defines migrate"):
            migrate.run(self.repo, self.p, now=self.now)

    def test_a_migration_reports_every_state_path_it_wrote(self):
        """Nothing rides in the migration commit: a state path the migration
        changed without returning it stops the job."""
        self.commit({"migrations/silent.py": MIGRATION.replace(
            "return store.write_staged()", "store.write_staged()\n    return []")})
        with self.assertRaisesRegex(state.StateError, "unrelated state paths"):
            migrate.run(self.repo, self.p, now=self.now)

    def test_no_code_reads_an_earlier_shape(self):
        """A record in a shape the schema refuses is invalid state: only a
        one-shot migration rewrites it."""
        legacy = dict(self.rec)
        del legacy["paused_reason"]
        self.rec = legacy
        self.commit({})
        self.assertFalse(migrate.pending(self.repo, self.p))
        self.assertEqual(migrate.run(self.repo, self.p, now=self.now), [])
        with self.assertRaises(state.StateError):
            state.StateStore(self.repo, self.p).load_all("contributions")


    def test_validate_checks_the_state_a_pending_migration_leaves(self):
        """While a one-shot migration is pending, `state validate` validates
        the state as that migration leaves it, on a copy: the record in the
        earlier shape is accepted once the migration rewrites it, and the
        checkout is not changed."""
        legacy = dict(self.rec)
        del legacy["paused_reason"]
        self.rec = legacy
        self.commit({})
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(state.validate_checkout(self.repo, load_policy()), 1)
        restore = ("from pipeline import state\n\n\ndef migrate(root, policy, *, now, run=None):\n"
                   "    store = state.StateStore(root, policy, run=run)\n"
                   "    for rel, record in state._read_kind(root, \"contributions\"):\n"
                   "        store.stage(\"contributions\", dict(record, paused_reason=None))\n"
                   "    return store.write_staged()\n")
        self.commit({"migrations/restore_reason.py": restore})
        before = (self.repo / self.path).read_text()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(state.validate_checkout(self.repo, load_policy()), 0)
        self.assertEqual((self.repo / self.path).read_text(), before)
        self.assertTrue((self.repo / "migrations/restore_reason.py").is_file())


if __name__ == "__main__":
    unittest.main()
