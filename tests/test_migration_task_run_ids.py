# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The one-shot migration ``migrations/task_run_ids.py``: every task file
committed before the controller recorded the run of its task gets the run
the checkout names for it, or ``null``."""
import json
import tempfile
import unittest
from pathlib import Path

import migrate
import schemas
import task_build
from common import canonical_json
from tests.helpers import policy

ROOT = Path(__file__).resolve().parents[1]
PATH = "migrations/task_run_ids.py"
migration = migrate.load(ROOT, PATH)
CID = "example--proj/12"
T = "2026-11-18T12:00:00+00:00"


def task(key: str, **over) -> dict:
    return {"schema_version": 1, "evidence_id": task_build.evidence_id(key),
            "contribution_id": CID, "kind": "task", "policy_version": "p", "collected_at": T,
            "summary": "s", "data": {"dedupe_key": key}, **over}


def report(key: str, run: str, kind: str = "worker_report") -> dict:
    return {"kind": kind, "data": {"work": {"dedupe_key": key, "worker_run_id": run}}}


def event(sequence: int, kind: str, *, work=None, to=None, cause=("tick", "x")) -> dict:
    return {"contribution_id": CID, "sequence": sequence, "kind": kind,
            "cause": {"type": cause[0], "id": cause[1]},
            "details": {k: v for k, v in (("work", work), ("to_state", to)) if v}}


class TestRunIds(unittest.TestCase):
    def test_a_worker_report_names_the_run_of_its_task(self):
        t = task("k:development_patch")
        self.assertEqual(migration.run_ids([t], [report("k:development_patch", "41")], {}),
                         {t["evidence_id"]: "41"})
        q = report("k:development_patch", "42", "worker_question")
        self.assertEqual(migration.run_ids([t], [q], {}), {t["evidence_id"]: "42"})

    def test_the_first_result_after_the_start_of_a_task_is_its_run(self):
        plan, patch, lost = task("k:planning"), task("k:patch"), task("k:lost")
        log = [event(0, "dispatch_planning", work="k:planning", to="planning.agent_running"),
               # A retry of the old dispatcher names its own run, not the task's.
               event(1, "retry_dispatch", work="k:planning", to="planning.agent_running",
                     cause=("tick", "dispatcher-9")),
               event(2, "admit_development", cause=("result", "100")),
               event(3, "request_patch", work="k:patch", to="development.agent_running"),
               event(4, "record_late_effect", cause=("result", "99")),
               event(5, "record_publish_success", cause=("result", "101")),
               event(6, "record_publish_success", cause=("result", "102")),
               event(7, "request_patch", work="k:lost", to="development.agent_running")]
        self.assertEqual(migration.run_ids([plan, patch, lost], [], {CID: log}),
                         {plan["evidence_id"]: "100", patch["evidence_id"]: "101",
                          lost["evidence_id"]: None})

    def test_a_task_file_with_a_run_id_is_left(self):
        for value in ("7", None):
            self.assertEqual(migration.run_ids([task("k", run_id=value)], [], {}), {})


class TestMigration(unittest.TestCase):
    def test_every_task_file_gets_a_run_id_and_stays_valid(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".state/evidence").mkdir(parents=True)
            (root / f".state/events/{CID.replace('/', '--')}").mkdir(parents=True)
            known, unknown = task("k:planning"), task("k:patch")
            for t in (known, unknown):
                (root / f".state/evidence/{t['evidence_id']}.json").write_text(canonical_json(t))
            for e in (event(0, "dispatch_planning", work="k:planning",
                            to="planning.agent_running"),
                      event(1, "admit_development", cause=("result", "100"))):
                (root / f".state/events/{CID.replace('/', '--')}/{e['sequence']:08d}.json"
                 ).write_text(canonical_json(e))
            written = migration.migrate(root, policy(), now=T)
            self.assertEqual(sorted(written), sorted(
                f".state/evidence/{t['evidence_id']}.json" for t in (known, unknown)))
            for t, run in ((known, "100"), (unknown, None)):
                stored = json.loads((root / f".state/evidence/{t['evidence_id']}.json")
                                    .read_text())
                self.assertEqual(stored, dict(t, run_id=run))
                schemas.validate("evidence", stored)
            self.assertEqual(migration.migrate(root, policy(), now=T), [])


if __name__ == "__main__":
    unittest.main()
