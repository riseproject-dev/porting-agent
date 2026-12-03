# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Every standing migration of the committed state is spent: on the `.state`
of this checkout, none selects a file and none would change one.

This is the one test that reads the live `.state` (``test_no_live_state``):
it is the proof that the standing migrations can be deleted, and it leaves
with them.
"""
import json
import unittest
from pathlib import Path

import engine
import migrate
import state
from common import STATE_KINDS, STATE_ROOT, load_policy

ROOT = Path(__file__).resolve().parents[1]


def records(kind: str) -> list[tuple[str, dict]]:
    directory = ROOT / STATE_ROOT / kind
    return [(path.relative_to(ROOT).as_posix(), json.loads(path.read_text(encoding="utf-8")))
            for path in sorted(directory.rglob("*.json"))]


class TestSpentMigrations(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.policy = load_policy()
        cls.contributions = records("contributions")

    def test_the_ledger_holds_contributions(self):
        self.assertTrue(self.contributions)

    def test_no_migration_is_pending(self):
        self.assertEqual(migrate.one_shot(ROOT), [])
        self.assertEqual(state.pending_text_migrations(ROOT), [])
        self.assertEqual(state.pending_record_migrations(ROOT, self.policy), [])
        self.assertEqual(state._pending_record_migrations(ROOT, self.policy), [])
        self.assertFalse(migrate.pending(ROOT, self.policy))

    def test_no_record_carries_a_historic_name(self):
        for kind in STATE_KINDS:
            for rel, record in records(kind):
                with self.subTest(rel):
                    self.assertFalse(state.needs_name_migration(kind, record))
                    self.assertEqual(state.migrate_names(kind, record), (record, []))
                    self.assertEqual(state.migrated_view(kind, record), record)
                    self.assertFalse(state._awaits_migration(rel, record))

    def test_no_contribution_is_selected_by_a_shape_migration(self):
        for rel, record in self.contributions:
            with self.subTest(rel):
                self.assertEqual(engine.with_current_names(record), (record, []))
                self.assertFalse(state.needs_branch_migration(record))
                self.assertFalse(state.needs_field_migration(record))
                self.assertEqual(engine.with_defaults(record), (record, [], []))
                self.assertFalse(state.needs_release_resume(record))
                self.assertFalse(state.needs_ci_wait_resume(record))

    def test_no_contribution_holds_a_refund(self):
        for rel, record in self.contributions:
            with self.subTest(rel):
                events = state.contribution_events(ROOT, record["contribution_id"])
                now = record["updated_at"]
                self.assertFalse(state.needs_plan_gate_refund(record))
                self.assertIsNone(state.migrate_plan_gate_refund(
                    record, events, policy=self.policy, now=now))
                self.assertIsNone(state.migrate_rejection_refund(
                    record, events, policy=self.policy, now=now))
                self.assertIsNone(state.migrate_clarification_recovery(
                    record, events, policy=self.policy, now=now))

    def test_no_contribution_holds_an_old_counter(self):
        old = (*engine.MERGED_STREAK_FIELDS, *engine.MERGED_READ_FIELDS,
               *engine.MERGED_CALL_FIELDS, engine.RETIRED_BUDGET_FIELD)
        for rel, record in self.contributions:
            with self.subTest(rel):
                budget = record["budget"]
                self.assertEqual(engine.merged_budget(record), (budget, [], []))
                self.assertEqual([name for name in old if name in budget], [])
                self.assertFalse(set(engine.MERGED_RERUN_FIELDS) & set(budget["reruns"]))
                pending = record.get("pending_human_action") or {}
                self.assertNotIn(pending.get("counter"), engine.RETIRED_COUNTERS)
                self.assertNotIn(pending.get("kind"), engine.RETIRED_PENDING_KINDS)
                self.assertNotIn(engine.state_key(record), engine.RETIRED_STATES)


if __name__ == "__main__":
    unittest.main()
