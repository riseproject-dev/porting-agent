# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The record migration that refunds the charges of the gateway's denial of
queue completion.

The planner runs of ``example-org--widget/7`` could not finish their Claim:
the MCP gateway denied them `work_queue_claim_finish`, and a dispatcher run
launched a run for the orphaned Work of a removed contribution instead of
this task. The controller charged `dispatch_recovery` for the lost dispatches
(events 3 and 4 of the live record) and would wait for a human on the next.
The migration returns them, once, until ``engine.CLAIM_DENIED_CUTOFF``."""

from __future__ import annotations

import copy
import json
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import engine
import reconcile
import state
import tasks
from tests.helpers import policy

FIXTURE = Path(__file__).parent / "fixtures" / "live-widget-claim-denied"
POLICY = policy()
CID = "example-org--widget/7"
NAME = "example-org--widget--7"
NOW = "2026-11-30T19:30:00+00:00"
FACTS = ("task_terminal_without_result",)


def _utc(text: str) -> datetime:
    return datetime.fromisoformat(text).astimezone(timezone.utc)


def run(rid: int, created: str, status: str = "completed", conclusion: str = "success") -> dict:
    return {"id": rid, "created_at": created.replace("+00:00", "Z"), "status": status,
            "conclusion": conclusion}


class _Store(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.events = self.root / f".state/events/{NAME}"
        shutil.copytree(FIXTURE / "events", self.events)
        self.record = json.loads((FIXTURE / "record.json").read_text())
        self.write(self.record)

    def write(self, record):
        path = self.root / f".state/contributions/{NAME}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record, indent=2, sort_keys=True))

    def read(self) -> dict:
        return json.loads((self.root / f".state/contributions/{NAME}.json").read_text())

    def apply(self, now=NOW):
        return state.apply_pending_record_migrations(self.root, POLICY, now=now)

    def migrations(self) -> list[dict]:
        return [e for e in state.contribution_events(self.root, CID)
                if e["kind"] == state.CLAIM_DENIED_MIGRATED]

    def store(self, done):
        events = state.contribution_events(self.root, CID)
        done.event["sequence"] = events[-1]["sequence"] + 1
        (self.events / f"{done.event['sequence']:08d}.json").write_text(json.dumps(done.event))
        self.write(done.record)

    def take(self, verb, at, **kwargs):
        record = self.read()
        done = engine.try_apply_transition(record, verb, policy=POLICY, now=at, **kwargs)
        self.assertIsInstance(done, engine.Applied, done)
        self.store(done)
        return done

    def lose_dispatch(self, rid: int, at: str):
        """The row a tick takes for a dispatcher run that left the task
        unclaimed, as dispatch recovery decides it."""
        record = self.read()
        aw = record["active_task"]
        runs = [run(46477511070, "2026-11-30T17:50:00+00:00"),
                run(46482122138, "2026-11-30T18:10:00+00:00"),
                run(rid, at)]
        new, event, decision = reconcile._lost_dispatch(
            record, aw, runs[-1], len([r for r in runs if _utc(r["created_at"].replace("Z", "+00:00"))
                                       >= _utc(aw.get("dispatch_counted_from") or aw["requested_at"])]),
            now=_utc(at) + timedelta(minutes=5), policy=POLICY)
        self.assertIsNotNone(new, decision)
        events = state.contribution_events(self.root, CID)
        event["sequence"] = events[-1]["sequence"] + 1
        (self.events / f"{event['sequence']:08d}.json").write_text(json.dumps(event))
        self.write(new)
        return decision

    def recovery(self, runs, now, queue_state="available", retries=None):
        contributions = {"c": self.read()}
        graph = tasks.graph_id(contributions["c"]["active_task"]["dedupe_key"])
        relaunch, staged, report = reconcile.dispatch_recovery(
            contributions, runs=runs, queue_works={graph: queue_state},
            now=_utc(now), policy=POLICY, queue_retries=retries or {}, pipeline_failures={},
            pipeline="a" * 64)
        return relaunch, staged, report


class TestLiveRecord(_Store):
    def test_events_3_and_4_are_refunded_and_the_task_stays_in_flight(self):
        self.assertEqual(state.pending_record_migrations(self.root, POLICY),
                         [f".state/contributions/{NAME}.json"])
        self.apply()
        [event] = self.migrations()
        self.assertEqual(event["details"]["refunded"], [3, 4])
        self.assertEqual(event["details"]["returned"], {"dispatch_recovery": 2})
        self.assertIsNone(event["details"]["returned_to"])
        record = self.read()
        self.assertEqual(record["active_task"]["dispatch_counted_from"], NOW)
        self.assertEqual((record["phase"], record["activity"], record["revision"]),
                         ("planning", "agent_running", 0))
        self.assertEqual(record["active_task"]["dedupe_key"],
                         self.record["active_task"]["dedupe_key"])
        self.assertEqual(record["budget"], self.record["budget"])

    def test_it_is_idempotent(self):
        self.apply()
        self.assertEqual(state.pending_record_migrations(self.root, POLICY), [])
        self.assertEqual(self.apply(now="2026-11-30T19:35:00+00:00"), [])
        self.assertEqual(len(self.migrations()), 1)

    def test_the_next_tick_launches_a_fresh_dispatch_without_a_charge(self):
        runs = [run(46477511070, "2026-11-30T17:50:00+00:00"),
                run(46482122138, "2026-11-30T18:10:00+00:00"),
                run(46483000000, "2026-11-30T18:20:00+00:00")]
        # Without the refund, the third dispatcher run since the request
        # that leaves the task unclaimed exhausts the recovery.
        _, staged, _ = self.recovery(runs, "2026-11-30T19:40:00+00:00")
        self.assertEqual([e["kind"] for kind, e in staged if kind == "events"],
                         ["exhaust_recovery"])
        self.apply()
        relaunch, staged, report = self.recovery(runs, "2026-11-30T19:40:00+00:00")
        self.assertEqual(staged, [])
        self.assertEqual([r["type"] for r in relaunch], ["relaunch_dispatcher"])
        self.assertIn("relaunch", report[0]["decision"])
        self.assertEqual(report[0]["dispatcher_runs"], [])

    def test_a_lost_dispatch_after_the_cutoff_is_the_tasks(self):
        self.apply()
        self.lose_dispatch(46490000000, "2026-12-01T02:10:00+00:00")
        self.assertEqual(state.pending_record_migrations(self.root, POLICY), [])

    def test_a_further_lost_dispatch_in_the_window_is_refunded_too(self):
        self.apply()
        self.lose_dispatch(46484000000, "2026-11-30T19:45:00+00:00")
        self.apply(now="2026-11-30T19:55:00+00:00")
        self.assertEqual([e["details"]["refunded"] for e in self.migrations()], [[3, 4], [6]])
        self.assertEqual(self.read()["active_task"]["dispatch_counted_from"],
                         "2026-11-30T19:55:00+00:00")

    def test_a_lost_dispatch_before_the_window_keeps_every_charge(self):
        path = self.events / "00000003.json"
        event = json.loads(path.read_text())
        event["at"] = "2026-11-30T17:44:59+00:00"
        path.write_text(json.dumps(event))
        self.assertEqual(self.apply(), [])
        self.assertNotIn("dispatch_counted_from", self.read()["active_task"])

    def test_a_fresh_task_drops_the_time(self):
        import controller
        self.apply()
        record = self.read()
        fresh = controller._fresh_task(record, record["active_task"], _utc(NOW))
        self.assertNotIn("dispatch_counted_from", fresh)

    def test_the_status_ledger_words_the_event(self):
        import status_ledger
        self.assertIn(state.CLAIM_DENIED_MIGRATED, status_ledger.RECORDED_KINDS)


class TestRetryAndExhaustion(_Store):
    def retry(self, at):
        task = copy.deepcopy(self.read()["active_task"])
        task["dedupe_key"] = f"{CID}@g0.r{self.read()['revision'] + 1}:planning"
        task["revision"] = self.read()["revision"] + 1
        task.pop("dispatch_counted_from", None)
        return self.take("allocate_task_retry", at, facts=FACTS, values={"active_task": task})

    def test_a_retry_of_the_window_is_refunded(self):
        self.retry("2026-11-30T19:00:00+00:00")
        record = self.read()
        self.assertEqual((record["budget"]["attempts_used"], record["active_task"]["attempt"]),
                         (2, 2))
        self.apply()
        record = self.read()
        self.assertEqual((record["budget"]["attempts_used"], record["active_task"]["attempt"]),
                         (1, 1))
        [event] = self.migrations()
        self.assertEqual(event["details"]["refunded"], [5])
        self.assertEqual(event["details"]["returned"], {"task_total": 1, "task_recovery": 1})

    def test_an_exhaustion_of_the_window_returns_to_planning(self):
        self.retry("2026-11-30T19:00:00+00:00")
        self.retry("2026-11-30T19:30:00+00:00")
        self.take("exhaust_recovery", "2026-11-30T20:00:00+00:00", facts=FACTS)
        record = self.read()
        self.assertEqual((record["activity"], record["pending_human_action"]["kind"]),
                         ("waiting_human", "task_failed"))
        self.apply(now="2026-11-30T20:05:00+00:00")
        record = self.read()
        self.assertEqual((record["phase"], record["activity"]), ("planning", "idle"))
        self.assertIsNone(record["pending_human_action"])
        self.assertIsNone(record["active_task"])
        self.assertEqual(record["budget"]["attempts_used"], 1)
        [event] = self.migrations()
        self.assertEqual(event["details"]["returned_to"], "planning.idle")
        self.assertEqual(event["details"]["refunded"], [5, 6, 7])

    def test_a_lost_dispatch_exhaustion_of_the_window_returns_to_planning(self):
        self.take("exhaust_recovery", "2026-11-30T19:00:00+00:00", facts=("dispatch_lost",),
                  counts={"dispatch_recovery": 3})
        self.assertEqual(self.read()["pending_human_action"]["kind"], "dispatch_failed")
        self.apply(now="2026-11-30T19:05:00+00:00")
        record = self.read()
        self.assertEqual((record["phase"], record["activity"]), ("planning", "idle"))
        self.assertEqual(self.migrations()[0]["details"]["returned_to"], "planning.idle")


if __name__ == "__main__":
    unittest.main()
