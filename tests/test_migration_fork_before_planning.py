# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The one-shot migration ``migrations/fork_before_planning.py``: what the
pipeline that provisioned the fork after planning left in the state is
rewritten for the pipeline that provisions it before, in one commit that
also removes the migration and this test."""
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

import capacity
import commands
import controller
import engine
import migrate
import recovery
import schemas
import state
import state_commit
from common import canonical_json
from tests.helpers import (
    NOW,
    apply_command,
    commit_files,
    contribution,
    git,
    holding_task,
    init_repo,
    policy,
)
from tests.test_operations import operation

ROOT = Path(__file__).resolve().parents[1]
PATH = "migrations/fork_before_planning.py"
TEST = "tests/test_migration_fork_before_planning.py"
OPEN = policy(read_only=False)
migration = migrate.load(ROOT, PATH)


def fixture(name):
    return json.loads((ROOT / "tests/fixtures" / name).read_text())


class TestMoved(unittest.TestCase):
    """A record of the retired phase, in the state it is provisioned from."""

    def pending(self, kind, counter):
        return {"kind": kind, "requested_at": NOW, "reminded_at": None, "escalated_at": None,
                "counter": counter}

    def stored(self, phase, activity, **over):
        rec = contribution(phase=phase, activity=activity, fork=None, plan_evidence_id="plan-1",
                           scope_paths=[".github/workflows/*"], scope_coverage_complete=True)
        rec.update(over)
        return rec

    def moved(self, rec):
        new, added, removed = migration.moved(rec)
        schemas.validate("contribution", new)
        self.assertEqual(engine.invariant_problems(new), [], new)
        # Moved again, it is unchanged.
        self.assertEqual(migration.moved(new), (new, [], []))
        return new, added, removed

    def test_the_idle_state_of_the_retired_phase_is_queued(self):
        rec = self.stored("provisioning", "idle")
        new, added, removed = self.moved(rec)
        self.assertEqual(engine.state_key(new), "queued.idle")
        self.assertEqual((new["plan_evidence_id"], new["scope_paths"], new["admission_class"],
                          new["scope_coverage_complete"]), (None, None, None, False))
        self.assertIn("state provisioning.idle", removed)
        self.assertIn("state queued.idle", added)
        for name in ("plan_evidence_id", "scope_paths", "scope_coverage_complete"):
            self.assertIn(name, removed)
        self.assertEqual((new["revision"], new["upstream"], new["tracking_issue"]),
                         (rec["revision"], rec["upstream"], rec["tracking_issue"]))

    def test_the_wait_of_the_retired_phase_keeps_a_resumable_pending_action(self):
        cases = (("provisioning_launch_exhausted", "operation_launch",
                  "provisioning_exhausted", "fork_provisioning"),
                 ("provisioning_operation_failed", None, "provisioning_failed", None),
                 ("base_branch_unavailable", "source_reads", "base_branch_unavailable",
                  "source_reads"),
                 ("upstream_unavailable", None, "upstream_unavailable", None))
        for kind, counter, new_kind, new_counter in cases:
            with self.subTest(kind=kind):
                rec = self.stored("provisioning", "waiting_human",
                                  pending_human_action=self.pending(kind, counter))
                new, added, removed = self.moved(rec)
                self.assertEqual(engine.state_key(new), "queued.waiting_human")
                self.assertEqual(new["pending_human_action"],
                                 self.pending(new_kind, new_counter))
                self.assertIsNone(new["plan_evidence_id"])
                if kind != new_kind:
                    self.assertIn(f"pending_human_action.kind {kind}", removed)
                    self.assertIn(f"pending_human_action.kind {new_kind}", added)
                self.assertIn((new_kind, new_counter), controller.PROVISIONING_WAITS)
                out = apply_command(new, commands.parse(
                    f'/upstreaming resume revision={new["revision"]} reason="fixed"'),
                    policy_=OPEN)
                self.assertEqual((out.accepted, out.verb, engine.state_key(out.record)),
                                 (True, "resume_provisioning", "queued.idle"), out.reason)

    def test_a_planning_state_without_a_fork_is_provisioned_first(self):
        task = holding_task(contribution(phase="planning", activity="agent_running"))[0]
        cases = {
            "planning.idle": self.stored("planning", "idle"),
            "planning.agent_running": dict(task, fork=None),
            "planning.waiting_human": self.stored(
                "planning", "waiting_human",
                pending_human_action=self.pending("planning_needs_clarification", None)),
        }
        for key, rec in cases.items():
            with self.subTest(state=key):
                self.assertEqual(engine.state_key(rec), key)
                new, added, removed = self.moved(rec)
                self.assertEqual(engine.state_key(new), "queued.idle")
                self.assertEqual((new["active_task"], new["pending_human_action"], new["fork"]),
                                 (None, None, None))
                self.assertIn(f"state {key}", removed)
                # The tick then begins its provisioning.
                tick = controller.tick(
                    contributions={"c": new}, operations={}, consumed={}, projects={}, policy=OPEN,
                    inputs=controller.Inputs(now=datetime.fromisoformat(NOW),
                                             pressure=capacity.Pressure(ok=True)))
                self.assertEqual([r["kind"] for k, r in tick.staged if k == "events"],
                                 ["begin_provisioning"])
                self.assertEqual(tick.requested_effects, [])

    def test_a_record_with_its_fork_or_in_another_phase_is_not_moved(self):
        for rec in (contribution(phase="planning", activity="idle"),
                    contribution(phase="queued", activity="idle", fork=None),
                    contribution(phase="queued", activity="provisioning", fork=None),
                    contribution(activity="fix_needed")):
            with self.subTest(state=engine.state_key(rec)):
                self.assertEqual(migration.moved(rec), (rec, [], []))

    def test_a_record_parked_from_the_retired_phase_names_queued(self):
        rec = contribution(phase="parked", activity="idle", fork=None,
                           previous_phase="provisioning", parked_reason="x")
        new, added, removed = migration.moved(rec)
        self.assertEqual((engine.state_key(new), new["previous_phase"]), ("parked.idle", "queued"))
        self.assertIn("previous_phase provisioning", removed)
        self.assertIn("previous_phase queued", added)
        schemas.validate("contribution", new)


class TestClosed(unittest.TestCase):
    def test_every_open_operation_of_the_retired_workflow_is_closed_as_failed(self):
        for status in ("planned", "applying", "uncertain"):
            with self.subTest(status=status):
                op = operation(status, kind="fork_provision")
                done = migration.closed(op, NOW)
                self.assertEqual((done["status"], done["operation_id"]),
                                 ("failed", op["operation_id"]))
                # The state publisher accepts the status change.
                self.assertIsNone(recovery.transition_problem(op, done))
                self.assertFalse(recovery.is_open(done))

    def test_a_closed_operation_and_any_other_kind_are_left(self):
        for status in ("confirmed", "failed", "not_launched"):
            self.assertIsNone(migration.closed(operation(status, kind="fork_provision"), NOW))
        for status in ("planned", "applying", "uncertain"):
            self.assertIsNone(migration.closed(operation(status, kind="dev_pr_create"), NOW))


class TestMigration(unittest.TestCase):
    """The run of the migration job, in a checkout."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.remote = Path(self.tmp.name) / "remote.git"
        git(Path(self.tmp.name), "init", "-q", "--bare", "-b", "main", str(self.remote))
        self.repo = init_repo(Path(self.tmp.name) / "control")
        git(self.repo, "remote", "add", "origin", str(self.remote))
        # CI runners have no global identity; the migrate job sets one with
        # scripts/git_identity.sh before state_commit runs.
        git(self.repo, "config", "user.name", "T")
        git(self.repo, "config", "user.email", "t@example.com")

    def tearDown(self):
        self.tmp.cleanup()

    def commit(self, records, operations=()):
        files = {PATH: (ROOT / PATH).read_text(), TEST: (ROOT / TEST).read_text()}
        for record in records:
            files[state.record_path("contributions", record)] = canonical_json(record)
        for op in operations:
            files[state.record_path("operations", op)] = canonical_json(op)
        base = commit_files(self.repo, files)
        git(self.repo, "push", "-q", "origin", "HEAD:refs/heads/main")
        return base

    def read(self, kind, record):
        return json.loads((self.repo / state.record_path(kind, record)).read_text())

    def events(self, record):
        return state.contribution_events(self.repo, record["contribution_id"])

    def test_a_request_whose_operation_is_uncertain_is_released_and_provisioned(self):
        """The request would otherwise wait in `queued.idle` for an operation
        that no workflow, receipt or row ever closes."""
        for status in ("planned", "applying", "uncertain"):
            with self.subTest(status=status):
                self.setUp()
                rec = contribution(phase="queued", activity="idle", fork=None)
                op = operation(status, kind="fork_provision", cid=rec["contribution_id"])
                rec.update(phase="provisioning", active_operation_id=op["operation_id"],
                           plan_evidence_id="plan-1")
                base = self.commit([rec], [op])
                self.assertTrue(migrate.pending(self.repo, OPEN))
                changed = migrate.run(self.repo, OPEN, now=NOW)
                record_path = state.record_path("contributions", rec)
                self.assertEqual(changed[-2:], [PATH, TEST])
                self.assertIn(record_path, changed)
                self.assertIn(state.record_path("operations", op), changed)
                new, closed = self.read("contributions", rec), self.read("operations", op)
                self.assertEqual((engine.state_key(new), new["active_operation_id"],
                                  new["plan_evidence_id"], closed["status"]),
                                 ("queued.idle", None, None, "failed"))
                [event] = self.events(rec)
                self.assertEqual((event["kind"], event["cause"], event["details"]["from_state"],
                                  event["details"]["to_state"],
                                  event["details"]["closed_operations"]),
                                 ("record_moved_before_planning",
                                  {"type": "migration", "id": "fork-before-planning"},
                                  "provisioning.idle", "queued.idle", [op["operation_id"]]))
                self.assertIn("active_operation_id", event["details"]["removed"])
                # One commit: the state written and the migration removed.
                records = state_commit.records_from_checkout(self.repo, "HEAD")
                removed = state_commit.removed_migrations(self.repo)
                self.assertEqual(removed, (PATH, TEST))
                sha = state_commit.publish(self.repo, remote="origin", branch="main",
                                           records_for=lambda tip: records, message="migrate",
                                           policy=OPEN, removed=removed)
                self.assertEqual(git(self.remote, "rev-parse", f"{sha}^"), base)
                names = git(self.remote, "diff-tree", "-r", "--name-status", "--no-commit-id",
                            base, sha).splitlines()
                self.assertIn(f"D\t{PATH}", names)
                self.assertIn(f"D\t{TEST}", names)
                self.assertIn(f"M\t{record_path}", names)
                # No later run finds the migration, and the state awaits none.
                git(self.repo, "fetch", "-q", "origin", "main")
                git(self.repo, "reset", "-q", "--hard", sha)
                self.assertFalse(migrate.pending(self.repo, OPEN))
                # The tick begins the provisioning: nothing fences it.
                tick = controller.tick(
                    contributions={"c": new}, operations={closed["operation_id"]: closed},
                    consumed={}, projects={}, policy=OPEN,
                    inputs=controller.Inputs(now=datetime.fromisoformat(NOW),
                                             pressure=capacity.Pressure(ok=True)))
                self.assertEqual([r["kind"] for k, r in tick.staged if k == "events"],
                                 ["begin_provisioning"])
                self.tearDown()

    def test_the_stored_canary_request_is_provisioned_before_any_task(self):
        rec = fixture("canary-m5-provisioning-state.json")
        op = fixture("canary-m5-provisioning-operation.json")
        other = fixture("canary-recovery-operation.json")
        self.assertEqual((engine.state_key(rec), rec["active_operation_id"], op["status"]),
                         ("provisioning.idle", op["operation_id"], "planned"))
        self.commit([rec], [op, other])
        migrate.run(self.repo, OPEN, now=NOW)
        new, closed = self.read("contributions", rec), self.read("operations", op)
        self.assertEqual((engine.state_key(new), new["active_operation_id"], closed["status"],
                          new["plan_evidence_id"], new["scope_paths"]),
                         ("queued.idle", None, "failed", None, None))
        # An operation of another kind is not touched.
        self.assertEqual(self.read("operations", other), other)
        project = fixture("canary-m5-project.json")
        issue = {"id": new["tracking_issue"]["id"], "number": new["tracking_issue"]["number"],
                 "title": "[upstreaming] ciso8601 riscv64 wheel support",
                 "body": new["tracking_issue"]["description"],
                 "labels": [{"name": "upstreaming-request"}]}
        result = controller.tick(
            contributions={"c": new},
            operations={closed["operation_id"]: closed, other["operation_id"]: other},
            consumed={}, projects={project["project_id"]: project}, policy=OPEN,
            inputs=controller.Inputs(now=datetime.fromisoformat("2026-11-22T03:00:00+00:00"),
                                     pressure=capacity.Pressure(ok=True),
                                     tracking_issues={1: issue}))
        final = [item for kind, item in result.staged if kind == "contributions"][-1]
        self.assertEqual((result.report["selected"], result.requested_effects), ([], []))
        self.assertEqual((engine.state_key(final), final["fork"]), ("queued.provisioning", None))
        self.assertEqual([item["kind"] for kind, item in result.staged if kind == "events"],
                         ["begin_provisioning"])

    def test_the_live_wait_of_a_clashing_fork_stays_a_wait(self):
        rec = fixture("live-widget-fork-clash/example-org--widget--6.json")
        self.commit([rec])
        migrate.run(self.repo, OPEN, now=NOW)
        new = self.read("contributions", rec)
        self.assertEqual(engine.state_key(new), "queued.waiting_human")
        self.assertEqual((new["pending_human_action"]["kind"],
                          new["pending_human_action"]["counter"]), ("provisioning_failed", None))
        self.assertEqual((new["plan_evidence_id"], new["scope_paths"], new["fork"]),
                         (None, None, None))
        self.assertEqual(self.events(rec)[-1]["details"]["closed_operations"], [])

    def test_a_state_with_nothing_to_move_only_loses_the_migration(self):
        rec = contribution(activity="fix_needed")
        done = operation("confirmed", kind="fork_provision", cid=rec["contribution_id"])
        base = self.commit([rec], [done])
        self.assertEqual(migrate.run(self.repo, OPEN, now=NOW), [PATH, TEST])
        self.assertEqual((self.read("contributions", rec), self.read("operations", done)),
                         (rec, done))
        self.assertEqual(self.events(rec), [])
        sha = state_commit.publish(self.repo, remote="origin", branch="main",
                                   records_for=lambda tip: {}, message="migrate", policy=OPEN,
                                   removed=state_commit.removed_migrations(self.repo))
        self.assertEqual(sorted(git(self.remote, "diff-tree", "-r", "--name-only",
                                    "--no-commit-id", base, sha).splitlines()), [PATH, TEST])


if __name__ == "__main__":
    unittest.main()
