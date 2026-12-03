# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The record migration that refunds the charges of the planning gate failure.

The planner runs of ``example-org--widget/6`` failed in the research gate after
their agent succeeded, so the controller charged `failed_tasks` and
`task_total` for each (event 3 of the live record) and, once spent, would wait
for a human. The migration returns them, once, until the fix is deployed
(``engine.PLAN_GATE_CUTOFF``)."""

from __future__ import annotations

import contextlib
import copy
import io
import json
import shutil
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

import capacity
import engine
import reconcile
import state
from tests.helpers import policy

FIXTURE = Path(__file__).parent / "fixtures" / "live-widget-plan-gate"
POLICY = policy()
CID = "example-org--widget/6"
NOW = "2026-11-30T12:00:00+00:00"
FACTS = ("task_terminal_without_result",)


class _Store(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.events = self.root / ".state/events/example-org--widget--6"
        shutil.copytree(FIXTURE / "events", self.events)
        self.record = engine.with_current_names(json.loads((FIXTURE / "record.json").read_text()))[0]
        # The fixture predates the removal of the operation records: the
        # field migration that drops their field is not the subject here.
        self.record.pop("active_operation_id", None)
        # It predates the four retry counters too: the record of the test is
        # the one the field migration leaves (``engine.merged_budget``).
        self.record = engine.with_defaults(self.record)[0]
        # The live record was planned before its fork existed. A record in
        # planning names its fork now (one without is moved back to
        # `queued.idle` before any other migration), so the record of the
        # test names the fork the controller creates before planning.
        self.record["fork"] = {"repository_id": 2, "name": "riseproject-upstreaming/widget",
                               "head_ref": "riscv64-dev",
                               "head_sha": self.record["upstream"]["base_sha"],
                               "pr_number": None}
        self.write(self.record)

    def write(self, record):
        path = self.root / ".state/contributions/example-org--widget--6.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record, indent=2, sort_keys=True))

    def read(self) -> dict:
        return json.loads((self.root / ".state/contributions/example-org--widget--6.json").read_text())

    def apply(self, now=NOW):
        return state.apply_pending_record_migrations(self.root, POLICY, now=now)

    def migrations(self) -> list[dict]:
        return [e for e in state.contribution_events(self.root, CID)
                if e["kind"] == state.PLAN_GATE_MIGRATED]

    def take(self, verb, at, **kwargs):
        """Take the row ``verb`` on the stored record at ``at``, store the
        record and its event, as a tick does."""
        record = self.read()
        done = engine.try_apply_transition(record, verb, policy=POLICY, now=at, facts=FACTS,
                                           **kwargs)
        self.assertIsInstance(done, engine.Applied, done)
        events = state.contribution_events(self.root, CID)
        done.event["sequence"] = events[-1]["sequence"] + 1
        (self.events / f"{done.event['sequence']:08d}.json").write_text(json.dumps(done.event))
        self.write(done.record)
        return done

    def retry(self, at):
        task = copy.deepcopy(self.read()["active_task"])
        task["dedupe_key"] = f"{CID}@g0.r{self.read()['revision'] + 1}:planning"
        task["revision"] = self.read()["revision"] + 1
        return self.take("allocate_task_retry", at, values={"active_task": task})


class TestLiveRecord(_Store):
    def test_event_3_is_refunded_and_the_record_stays_in_flight(self):
        self.assertEqual(state.pending_record_migrations(self.root, POLICY),
                         [".state/contributions/example-org--widget--6.json"])
        self.apply()
        [event] = self.migrations()
        self.assertEqual(event["details"]["refunded"], [3])
        self.assertEqual(event["details"]["returned"], {"task_total": 1, "failed_tasks": 1})
        self.assertIsNone(event["details"]["returned_to"])
        record = self.read()
        self.assertEqual((record["budget"]["attempts_used"], record["active_task"]["attempt"]), (1, 1))
        self.assertEqual((record["phase"], record["activity"], record["revision"]),
                         ("planning", "agent_running", 1))
        self.assertEqual(record["active_task"]["dedupe_key"], self.record["active_task"]["dedupe_key"])

    def test_it_is_idempotent(self):
        self.apply()
        self.assertEqual(state.pending_record_migrations(self.root, POLICY), [])
        self.assertEqual(self.apply(), [])
        self.assertEqual(len(self.migrations()), 1)

    def test_a_further_failure_of_the_run_in_flight_is_refunded_too(self):
        self.apply()
        self.retry("2026-11-30T14:00:00+00:00")
        record = self.read()
        self.assertEqual((record["budget"]["attempts_used"], record["active_task"]["attempt"]), (2, 2))
        self.apply(now="2026-11-30T14:05:00+00:00")
        record = self.read()
        self.assertEqual((record["budget"]["attempts_used"], record["active_task"]["attempt"]), (1, 1))
        self.assertEqual([e["details"]["refunded"] for e in self.migrations()], [[3], [5]])

    def test_a_failure_after_the_cutoff_is_the_tasks(self):
        self.apply()
        self.retry(engine.PLAN_GATE_CUTOFF)
        self.retry("2026-11-30T18:30:00+00:00")
        self.apply(now="2026-11-30T19:00:00+00:00")
        # The plan gate refunds nothing after its cutoff.
        self.assertEqual([e["details"]["refunded"] for e in self.migrations()], [[3]])
        self.assertEqual(self.read()["budget"]["attempts_used"], 3)

    def test_a_charge_before_the_window_is_the_tasks(self):
        for path in self.events.glob("*3.json"):
            event = json.loads(path.read_text())
            event["at"] = "2026-11-24T20:10:59+00:00"
            path.write_text(json.dumps(event))
        self.assertEqual(self.apply(), [])
        self.assertEqual(self.read()["budget"]["attempts_used"], 2)

    def test_a_charge_that_a_resume_started_again_is_not_refunded_twice(self):
        record = self.read()
        record["budget"]["attempts_used"] = 1
        self.write(record)
        resume = json.loads((self.events / "00000003.json").read_text())
        resume.update(sequence=4, kind="resume_planning", at="2026-11-30T11:30:00+00:00")
        resume["details"] = {"restarted": {"counter": "task_total", "count": 2}}
        (self.events / "00000004.json").write_text(json.dumps(resume))
        self.apply()
        record = self.read()
        self.assertEqual(record["budget"]["attempts_used"], 1)
        self.assertEqual(self.migrations()[0]["details"]["returned"], {"failed_tasks": 1})

    def test_the_status_ledger_words_the_event(self):
        import status_ledger
        self.assertIn(state.PLAN_GATE_MIGRATED, status_ledger.RECORDED_KINDS)


class TestExhaustion(_Store):
    def exhaust(self):
        self.retry("2026-11-30T13:00:00+00:00")
        self.take("exhaust_failed_tasks", "2026-11-30T14:00:00+00:00")
        record = self.read()
        self.assertEqual((record["activity"], record["pending_human_action"]["kind"]),
                         ("waiting_human", "task_failed"))

    def test_a_human_wait_that_the_gate_caused_returns_to_planning(self):
        self.exhaust()
        self.apply(now="2026-11-30T14:05:00+00:00")
        record = self.read()
        self.assertEqual((record["phase"], record["activity"]), ("planning", "idle"))
        self.assertIsNone(record["pending_human_action"])
        self.assertIsNone(record["active_task"])
        # The two retries are returned; the allocation of the first task is not.
        self.assertEqual(record["budget"]["attempts_used"], 1)
        [event] = self.migrations()
        self.assertEqual(event["details"]["refunded"], [3, 4, 5])
        self.assertEqual(event["details"]["returned_to"], "planning.idle")
        self.assertEqual(self.apply(now="2026-11-30T14:06:00+00:00"), [])

    def test_the_next_tick_requests_a_planning_task_not_a_human_wait(self):
        self.exhaust()
        self.apply(now="2026-11-30T14:05:00+00:00")
        snapshot = reconcile.Snapshot({"c": self.read()}, {}, {}, {})
        with contextlib.redirect_stderr(io.StringIO()):
            out = reconcile.tick(None, snapshot, policy=POLICY,
                                 now=datetime.fromisoformat("2026-11-30T14:10:00+00:00"),
                                 publications=[], pressure=capacity.Pressure(ok=True),
                                 observe=False, pipeline="a" * 64)
        self.assertEqual([e["kind"] for kind, e in out.staged if kind == "events"],
                         ["dispatch_planning"])
        [record] = [r for kind, r in out.staged if kind == "contributions"]
        self.assertEqual((record["phase"], record["activity"]), ("planning", "agent_running"))

    def test_a_wait_after_the_cutoff_or_after_a_human_acted_stays(self):
        self.exhaust()
        # A human resumed it: the latest event is not the exhaustion.
        record = self.read()
        resume = json.loads((self.events / "00000005.json").read_text())
        resume.update(sequence=6, kind="resume_planning", at="2026-11-30T14:30:00+00:00")
        resume["cause"] = {"type": "command", "id": "c1"}
        resume["details"] = {"verb": "resume_planning", "from_state": "planning.waiting_human",
                             "to_state": "planning.waiting_human"}
        (self.events / "00000006.json").write_text(json.dumps(resume))
        self.apply(now="2026-11-30T14:35:00+00:00")
        record = self.read()
        self.assertEqual(record["activity"], "waiting_human")


if __name__ == "__main__":
    unittest.main()
