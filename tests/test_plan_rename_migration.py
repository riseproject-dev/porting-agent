# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The name migration of the plan rename on the committed state.

``tests/fixtures/plan-rename`` holds the contributions, projects, plan
evidence, and the events of the parked contribution as the controller
committed them before the planning phase and its plan were renamed from
`investigation` and `dossier`, and before the requested task was named
`active_task` instead of `active_work`. The controller rewrites them by itself,
in one evented state-only commit with one event for each rename, and changes
nothing but the names; the events stay as they were written and are read under
the current names.
"""

import io
import json
import shutil
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import engine
import lifecycle
import migrate
import state
import status_ledger
from common import canonical_json
from tests.helpers import git, init_repo, policy

FIXTURES = Path(__file__).parent / "fixtures" / "plan-rename"
NOW = "2026-11-23T20:00:00+00:00"
LIVE = ".state/contributions/closeio--ciso8601--1.json"
PARKED = ".state/contributions/sample-dev--widget--3.json"
LIVE_PLAN = ".state/evidence/dossier-closeio--ciso8601--1-r2.json"
PARKED_PLAN = ".state/evidence/dossier-sample-dev--widget--3-r0.json"
PROJECTS = (".state/projects/closeio--ciso8601.json", ".state/projects/sample-dev--widget.json")
LIVE_EVENT = ".state/events/closeio--ciso8601--1/00000000.json"
PARKED_EVENT = ".state/events/sample-dev--widget--3/00000004.json"
LIVE_TASK_EVENT = ".state/events/closeio--ciso8601--1/00000001.json"
PARKED_TASK_EVENT = ".state/events/sample-dev--widget--3/00000005.json"
# The fixture also predates the removal of the operation records: the field
# migration drops `active_operation_id`, with its own event, after the renames.
LIVE_FIELD_EVENT = ".state/events/closeio--ciso8601--1/00000002.json"
PARKED_FIELD_EVENT = ".state/events/sample-dev--widget--3/00000006.json"
MIGRATED = sorted([LIVE, PARKED, LIVE_PLAN, PARKED_PLAN, *PROJECTS, LIVE_EVENT, PARKED_EVENT,
                   LIVE_TASK_EVENT, PARKED_TASK_EVENT, LIVE_FIELD_EVENT, PARKED_FIELD_EVENT])


def flat(value, prefix=""):
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            out.update(flat(item, f"{prefix}{key}."))
        return out
    return {prefix[:-1]: value}


def changed(before: dict, after: dict) -> dict:
    a, b = flat(before), flat(after)
    return {k: (a.get(k, "-"), b.get(k, "-")) for k in sorted(set(a) | set(b))
            if a.get(k, "-") != b.get(k, "-")}


def fixture(rel: str) -> dict:
    return json.loads((FIXTURES / rel.removeprefix(".state/")).read_text())


class StateCopy(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = init_repo(Path(self.tmp.name) / "repo")
        shutil.copytree(FIXTURES, self.repo / ".state")
        git(self.repo, "add", ".state")
        git(self.repo, "commit", "-q", "-m", "base")
        self.base = git(self.repo, "rev-parse", "HEAD")
        self.p = policy()

    def tearDown(self):
        self.tmp.cleanup()

    def read(self, rel: str) -> dict:
        return json.loads((self.repo / rel).read_text())


class TestNameMigration(StateCopy):
    def test_validation_admits_the_pending_shape(self):
        self.assertEqual(state.pending_record_migrations(self.repo, self.p),
                         sorted([LIVE, PARKED, LIVE_PLAN, PARKED_PLAN, *PROJECTS]))
        store = state.StateStore(self.repo, self.p)
        for kind in ("contributions", "projects", "evidence", "events"):
            store.load_all(kind)

    def test_the_controller_commits_only_the_migration(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = migrate.main(["--root", str(self.repo)])
        self.assertEqual((code, stderr.getvalue()), (0, ""))
        self.assertEqual(sorted(stdout.getvalue().split()), MIGRATED)

    def test_migration_events_record_the_workflow_run(self):
        env = {"GITHUB_RUN_ID": "4242", "GITHUB_RUN_ATTEMPT": "2"}
        with mock.patch.dict("os.environ", env):
            state.apply_pending_record_migrations(self.repo, self.p, now=NOW,
                                                  run=state.run_from_env())
        for rel in (LIVE_EVENT, PARKED_EVENT, LIVE_TASK_EVENT, PARKED_TASK_EVENT):
            self.assertEqual(self.read(rel)["run"], {"id": 4242, "attempt": 2})

    def test_the_controller_records_its_run_on_migration_events(self):
        env = {"GITHUB_RUN_ID": "4242", "GITHUB_RUN_ATTEMPT": "1"}
        with redirect_stdout(io.StringIO()), mock.patch.dict("os.environ", env):
            result = migrate.main(["--root", str(self.repo)])
        self.assertEqual(result, 0)
        for rel in (LIVE_EVENT, PARKED_EVENT, LIVE_TASK_EVENT, PARKED_TASK_EVENT):
            self.assertEqual(self.read(rel)["run"], {"id": 4242, "attempt": 1})

    def test_only_the_names_change(self):
        written = state.apply_pending_record_migrations(self.repo, self.p, now=NOW)
        self.assertEqual(sorted(written), MIGRATED)
        def outside_budget(rel):
            return {k: v for k, v in changed(fixture(rel), self.read(rel)).items()
                    if not k.startswith("budget.")}

        self.assertEqual(outside_budget(LIVE), {
            "active_work": (None, "-"), "active_task": ("-", None),
            "active_operation_id": (None, "-"), "updated_at": (fixture(LIVE)["updated_at"], NOW),
            "dossier_evidence_id": ("dossier-closeio--ciso8601--1-r2", "-"),
            "plan_evidence_id": ("-", "dossier-closeio--ciso8601--1-r2")})
        self.assertEqual(outside_budget(PARKED), {
            "active_work": (None, "-"), "active_task": ("-", None),
            "active_operation_id": (None, "-"), "updated_at": (fixture(PARKED)["updated_at"], NOW),
            "dossier_evidence_id": (None, "-"), "plan_evidence_id": ("-", None),
            "previous_phase": ("investigation", "planning")})
        # The budget: the renamed count of planning runs is one of the
        # streaks the field migration then merges into `failed_tasks`, with
        # the other counters the four retry counters replaced.
        for rel, failed in ((LIVE, 1), (PARKED, 0)):
            before = fixture(rel)["budget"]
            self.assertEqual(before["investigation_attempts"], 0)
            self.assertEqual(self.read(rel)["budget"], {
                "policy_id": before["policy_id"], "attempts_used": before["attempts_used"],
                "failed_tasks": failed,
                "reruns": {"head_sha": before["reruns"]["head_sha"], "count": 0},
                "github_failures": lifecycle.fresh_github_failures(),
                "spent_estimate_usd_cents": before["spent_estimate_usd_cents"]})
        self.assertEqual(fixture(LIVE)["budget"]["no_progress_streak"], 1)
        for rel in (LIVE_PLAN, PARKED_PLAN):
            self.assertEqual(changed(fixture(rel), self.read(rel)), {"kind": ("dossier", "plan")})
        for rel in PROJECTS:
            self.assertEqual(changed(fixture(rel), self.read(rel)), {
                "dossier_evidence_id": (None, "-"), "plan_evidence_id": ("-", None)})
        live = self.read(LIVE)
        self.assertEqual((engine.state_key(live), live["revision"], live["pending_human_action"]),
                         ("handoff.awaiting_submission", 6, fixture(LIVE)["pending_human_action"]))

    def test_one_event_per_rename_names_what_it_renamed(self):
        state.apply_pending_record_migrations(self.repo, self.p, now=NOW)
        event = self.read(LIVE_EVENT)
        self.assertEqual((event["kind"], event["cause"], event["from"], event["to"],
                          event["revision_bumped"]),
                         (state.NAMES_MIGRATED, {"type": "migration", "id": state.NAME_MIGRATION},
                          {}, {}, False))
        self.assertEqual(event["details"], {
            "from_state": "handoff.awaiting_submission", "to_state": "handoff.awaiting_submission",
            "renamed": ["dossier_evidence_id", "budget.investigation_attempts"],
            "evidence": ["dossier-closeio--ciso8601--1-r2"], "projects": ["closeio--ciso8601"]})
        parked = self.read(PARKED_EVENT)
        self.assertEqual(parked["details"]["renamed"],
                         ["dossier_evidence_id", "budget.investigation_attempts",
                          "previous_phase=investigation"])
        self.assertFalse(status_ledger.notifies(event, "handoff.awaiting_submission",
                                                "handoff.awaiting_submission"))
        self.assertIn("current names", status_ledger.RECORDED_KINDS[event["kind"]])
        # The task rename is its own event, after the plan rename.
        task_event = self.read(LIVE_TASK_EVENT)
        self.assertEqual((task_event["kind"], task_event["cause"]),
                         (state.NAMES_MIGRATED, {"type": "migration", "id": lifecycle.TASK_RENAME}))
        self.assertEqual(task_event["details"], {
            "from_state": "handoff.awaiting_submission", "to_state": "handoff.awaiting_submission",
            "renamed": ["active_work"], "evidence": [], "projects": []})

    def test_the_migration_is_idempotent_and_the_state_valid(self):
        state.apply_pending_record_migrations(self.repo, self.p, now=NOW)
        self.assertEqual(state.pending_record_migrations(self.repo, self.p), [])
        self.assertEqual(state.apply_pending_record_migrations(self.repo, self.p, now=NOW), [])
        store = state.StateStore(self.repo, self.p)
        self.assertEqual(len(store.load_all("contributions")), 2)
        self.assertEqual(len(store.load_all("events")), 10)

    def test_the_state_publisher_accepts_the_migration_commit(self):
        state.apply_pending_record_migrations(self.repo, self.p, now=NOW)
        git(self.repo, "add", ".state")
        git(self.repo, "commit", "-q", "-m", "state")
        candidate = git(self.repo, "rev-parse", "HEAD")
        report = state.validate_state_diff(self.repo, self.base, candidate, self.p)
        self.assertTrue(report.ok, report.problems)
        self.assertEqual(sorted(report.changed), MIGRATED)
        # Writing a historic name again is refused by the same final check.
        for rel in (LIVE, LIVE_PLAN, PROJECTS[0]):
            (self.repo / rel).write_text(canonical_json(fixture(rel)))
            git(self.repo, "add", ".state")
            git(self.repo, "commit", "-q", "-m", "old")
            old = git(self.repo, "rev-parse", "HEAD")
            problems = state.validate_state_diff(self.repo, candidate, old, self.p).problems
            self.assertTrue(any("awaits the record migration" in p for p in problems), problems)
            git(self.repo, "reset", "-q", "--hard", candidate)

    def test_requested_planning_task_under_the_historic_task_fails_closed(self):
        record = fixture(PARKED)
        record.update(phase="investigation", activity="agent_running", previous_phase=None,
                      parked_reason=None, active_work={
                          "dedupe_key": "sample-dev--widget/3@g0.r0:investigation",
                          "task": "investigation", "revision": 0, "generation": 0, "attempt": 1,
                          "requested_at": NOW, "deadline_at": NOW, "launched_at": None,
                          "reason_ids": [], "feedback_evidence_ids": []})
        (self.repo / PARKED).write_text(canonical_json(record))
        with self.assertRaises(state.StateError):
            state.pending_record_migrations(self.repo, self.p)
        problems = state.check_blob(PARKED, canonical_json(record).encode(), self.p)
        self.assertTrue(any("historic task investigation" in p for p in problems), problems)

    def test_a_record_in_the_historic_phase_is_renamed(self):
        record = fixture(PARKED)
        record.update(phase="investigation", activity="waiting_human", previous_phase=None,
                      parked_reason=None, pending_human_action={
                          "kind": "investigation_failed", "requested_at": NOW,
                          "reminded_at": None, "escalated_at": None,
                          "counter": "investigation_attempts"})
        new, renamed = state.migrate_names("contributions", record)
        self.assertEqual(engine.state_key(new), "planning.waiting_human")
        self.assertEqual((new["pending_human_action"]["kind"],
                          new["pending_human_action"]["counter"]),
                         ("planning_failed", "planning_attempts"))
        self.assertIn("phase=investigation", renamed)
        self.assertEqual(state.check_blob(PARKED, canonical_json(record).encode(), self.p), [])

    def test_a_field_under_both_names_fails_closed(self):
        record = dict(fixture(LIVE), plan_evidence_id=None)
        with self.assertRaises(state.StateError):
            state.migrate_names("contributions", record)


class TestHistoricEvents(unittest.TestCase):
    """Committed events keep the names they were written with."""

    def events(self):
        directory = FIXTURES / "events" / "sample-dev--widget--3"
        return [json.loads(p.read_text()) for p in sorted(directory.glob("*.json"))]

    def test_events_are_valid_and_never_rewritten(self):
        p = policy()
        for path in sorted((FIXTURES / "events").rglob("*.json")):
            rel = ".state/" + path.relative_to(FIXTURES).as_posix()
            self.assertEqual(state.check_blob(rel, path.read_bytes(), p), [])
            self.assertFalse(state.needs_name_migration("events", json.loads(path.read_text())))

    def test_historic_names_are_read_as_the_current_ones(self):
        events = self.events()
        self.assertEqual(status_ledger.event_states(events)[1:], [
            ("queued.idle", "planning.idle"), ("planning.idle", "planning.agent_running"),
            ("planning.agent_running", "parked.idle")])
        record = state.migrate_names("contributions", fixture(PARKED))[0]
        text = status_ledger.table_message(events[3], record)
        self.assertTrue(text.startswith("`park_planning` by the Result of a requested task"), text)

    def test_every_historic_name_maps_to_a_current_name(self):
        verbs = {e.verb for e in lifecycle.table_edges()}
        for old, new in lifecycle.HISTORIC_NAMES.items():
            self.assertNotIn(old, verbs | set(lifecycle.LIFECYCLE) | set(lifecycle.BUDGETS))
            # A counter of the renames that the four retry counters replaced
            # since is mapped on by the field migration
            # (``engine.RETIRED_COUNTERS``).
            self.assertTrue(new in verbs or new in lifecycle.LIFECYCLE or new in lifecycle.BUDGETS
                            or lifecycle.BUDGETS.get(engine.RETIRED_COUNTERS.get(new))
                            or new in ("planning", "planning_failed", "plan", "plan_evidence_id",
                                       "active_task", "task_failed", "task_budget_exhausted"),
                            new)
        self.assertEqual(lifecycle.current_name("submit_upstream"), "submit_upstream")
        self.assertIsNone(lifecycle.current_name(None))


if __name__ == "__main__":
    unittest.main()
