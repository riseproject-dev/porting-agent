# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""A work-queue Policy that refuses every dispatch heals without a human.

The fixtures are the replayed ledger and the waiting record of the live
case: the planner profile was renamed from `investigator`, so gh-aw refused
every dispatch of `sample-dev--widget/3` and dispatch recovery waited for a human.
"""

from __future__ import annotations

import copy
import json
import shutil
import subprocess
import tempfile
import unittest
import unittest.mock
from datetime import datetime, timedelta
from pathlib import Path

import engine
import queue_policy
import reconcile
import task_history
import tasks
from tests.helpers import NOW, contribution, policy

ROOT = Path(__file__).parents[1]
FIXTURES = ROOT / "tests/fixtures/queue-policy"
REPOSITORY = "riseproject-dev/porting-agent"


def projection() -> dict:
    return json.loads((FIXTURES / "projection.json").read_text())


def waiting() -> dict:
    return json.loads((FIXTURES / "waiting-dispatch-failed.json").read_text())


def compiled() -> dict:
    return queue_policy.load_compiled(ROOT, sha="f" * 40, repository=REPOSITORY)


def reinstalled(at: datetime) -> dict:
    """The replay once the dispatcher has published the compiled policy at
    ``at``: the projection of the reinstall test of the dispatcher module."""
    p = projection()
    epoch = "epoch_" + "e" * 64
    p["policy"] = compiled()
    p["policy_epoch"] = epoch
    p["requests"]["policy-reinstall"] = {
        "at": int(at.timestamp() * 1000), "policy_epoch": epoch,
        "actor": {"role": "administrator"}, "request": {"id": "policy-reinstall", "kind": "policy"},
        "operations": [{"kind": "Policy", "epoch": epoch, "policy": p["policy"]}]}
    return p


class TestCompiledPolicy(unittest.TestCase):
    def test_the_dispatcher_lock_carries_one_compiled_policy(self):
        p = compiled()
        self.assertEqual(p["authorization"], "aw")
        profiles = p["pools"]["default"]["profiles"]
        self.assertEqual(sorted(profiles), ["planner", "worker"])
        self.assertEqual(p["pools"]["default"]["default_profile"], "planner")
        for name, profile in profiles.items():
            self.assertEqual(profile["workflow"], f".github/workflows/{name}.lock.yml")
            self.assertEqual(profile["ref"], "f" * 40)
            self.assertEqual(profile["effect_scope"], REPOSITORY)
        self.assertEqual(p["pools"]["default"]["allowed_repositories"], [REPOSITORY])

    def test_the_dispatch_budget_is_read_from_the_lock(self):
        lock = (ROOT / queue_policy.DISPATCHER_LOCK).read_text()
        self.assertEqual(queue_policy.dispatch_budget(lock), queue_policy.load_dispatch_budget(ROOT))
        self.assertEqual(queue_policy.dispatch_budget(
            lock.replace('DISPATCH_BUDGET: "16"', 'DISPATCH_BUDGET: "3"')), 3)
        for bad in ('DISPATCH_BUDGET: "0"', 'DISPATCH_BUDGET: "many"'):
            with self.assertRaises(queue_policy.PolicyConfigError):
                queue_policy.dispatch_budget(lock.replace('DISPATCH_BUDGET: "16"', bad))
        with self.assertRaises(queue_policy.PolicyConfigError):
            queue_policy.dispatch_budget(lock.replace('DISPATCH_BUDGET: "16"', 'X: "1"'))

    def test_the_proposal_command_writes_the_run_policy(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "proposal.json"
            self.assertEqual(queue_policy.main([
                "proposal", "--lock", str(ROOT / queue_policy.DISPATCHER_LOCK),
                "--sha", "f" * 40, "--repository", REPOSITORY, "--out", str(out)]), 0)
            self.assertEqual(json.loads(out.read_text()), compiled())

    def test_an_unknown_expression_or_two_policies_are_refused(self):
        lock = (ROOT / queue_policy.DISPATCHER_LOCK).read_text()
        with self.assertRaises(queue_policy.PolicyConfigError):
            queue_policy.compiled_policy(lock.replace("${{ github.sha }}", "${{ github.ref }}"),
                                         sha="f" * 40, repository=REPOSITORY)
        text = queue_policy.compiled_text(lock)
        changed = lock.replace(text.replace('"', '\\"'), text.replace("planner", "other").replace(
            '"', '\\"'), 1)
        self.assertNotEqual(changed, lock)
        with self.assertRaisesRegex(queue_policy.PolicyConfigError, "found 2"):
            queue_policy.compiled_text(changed)


class TestStatus(unittest.TestCase):
    def test_the_live_ledger_drops_the_renamed_profile(self):
        status = queue_policy.status(projection(), compiled())
        self.assertEqual(status["dropped"], ["default/investigator"])
        self.assertFalse(status["preserved"])
        self.assertTrue(status["quiescent"])
        self.assertEqual(status["installed_at"], "2026-11-22T02:04:43.546000+00:00")

    def test_refs_and_added_profiles_never_drop_a_profile(self):
        p = projection()
        p["policy"] = copy.deepcopy(compiled())
        moved = copy.deepcopy(compiled())
        for profile in moved["pools"]["default"]["profiles"].values():
            profile["ref"] = "0" * 40
            profile["logical_contract"] = "1" * 64
        moved["pools"]["default"]["profiles"]["extra"] = dict(
            moved["pools"]["default"]["profiles"]["worker"], workflow=".github/workflows/extra.lock.yml")
        self.assertTrue(queue_policy.status(p, moved)["preserved"])

    def test_the_dropped_reviewer_profile_is_reinstalled_on_a_quiescent_queue(self):
        """The queue installed before the review ran in the worker holds a
        `reviewer` profile the compiled policy no longer has: it is a dropped
        profile, which the dispatcher reinstalls on a quiescent queue, and
        nothing else is dropped."""
        p = projection()
        installed = copy.deepcopy(compiled())
        profiles = installed["pools"]["default"]["profiles"]
        profiles["reviewer"] = dict(profiles["worker"],
                                    workflow=".github/workflows/reviewer.lock.yml")
        p["policy"] = installed
        self.assertEqual(sorted(compiled()["pools"]["default"]["profiles"]),
                         ["planner", "worker"])
        status = queue_policy.status(p, compiled())
        self.assertEqual((status["preserved"], status["dropped"]), (False, ["default/reviewer"]))
        self.assertTrue(queue_policy.quiescent(p))

    def test_a_queue_with_live_task_or_a_held_dispatch_is_not_quiescent(self):
        p = projection()
        next(iter(p["works"].values()))["state"] = "available"
        self.assertFalse(queue_policy.quiescent(p))
        p = projection()
        next(iter(p["works"].values()))["barrier"] = "pending"
        self.assertFalse(queue_policy.quiescent(p))
        p = projection()
        next(iter(p["dispatches"].values()))["released"] = False
        self.assertFalse(queue_policy.quiescent(p))

    def test_no_queue_yet_is_preserved(self):
        self.assertEqual(queue_policy.status({}, compiled())["preserved"], True)

    def test_any_changed_boundary_of_the_policy_is_not_preserved(self):
        """gh-aw refuses every dispatch for a changed limit, retry, limits
        or per-account limit too, not only for a dropped profile."""
        for name, change in POLICY_CHANGES.items():
            with self.subTest(name):
                p = projection()
                p["policy"] = copy.deepcopy(compiled())
                moved = copy.deepcopy(compiled())
                change(moved)
                status = queue_policy.status(p, moved)
                self.assertFalse(status["preserved"])
                self.assertEqual(bool(status["dropped"]), name.startswith("dropped"))

    def test_a_ref_or_logical_contract_alone_is_preserved(self):
        p = projection()
        p["policy"] = copy.deepcopy(compiled())
        moved = copy.deepcopy(compiled())
        POLICY_UNCHANGED["refs"](moved)
        self.assertTrue(queue_policy.status(p, moved)["preserved"])

    @unittest.skipUnless(shutil.which("node"), "node needed")
    def test_the_check_matches_the_dispatcher_script(self):
        """``scripts/work_queue_policy.cjs`` decides the reinstall with its
        own ``preserved``; the controller must reach the same verdict for
        every case."""
        cases = [(name, change, False) for name, change in POLICY_CHANGES.items()]
        cases += [(name, change, True) for name, change in POLICY_UNCHANGED.items()]
        for name, change, expected in cases:
            with self.subTest(name):
                installed = copy.deepcopy(compiled())
                proposal = copy.deepcopy(compiled())
                change(proposal)
                self.assertEqual(queue_policy.preserved(installed, proposal), expected)
                self.assertEqual(cjs_preserved(installed, proposal), expected)


def _pool(policy_: dict) -> dict:
    return policy_["pools"]["default"]


POLICY_CHANGES = {
    "native_limit": lambda p: _pool(p).update(native_limit=_pool(p)["native_limit"] + 1),
    "logical_limit": lambda p: _pool(p).update(logical_limit=_pool(p)["logical_limit"] + 1),
    "per_account_limit": lambda p: _pool(p).update(per_account_limit=1),
    "retry": lambda p: _pool(p)["retry"].update(max_attempts=_pool(p)["retry"]["max_attempts"] + 1),
    "limits": lambda p: p["limits"].update(payload_bytes=p["limits"]["payload_bytes"] + 1),
    "mode": lambda p: p.update(mode="other"),
    "default_profile_authority": lambda p: _pool(p)["profiles"]["worker"].update(
        effect_scope="elsewhere"),
    "dropped_profile": lambda p: _pool(p)["profiles"].pop("worker"),
    "dropped_pool": lambda p: p["pools"].pop("default"),
}
POLICY_UNCHANGED = {
    "refs": lambda p: [profile.update(ref="0" * 40, logical_contract="1" * 64)
                       for profile in _pool(p)["profiles"].values()],
    "added_profile": lambda p: _pool(p)["profiles"].update(
        extra=dict(_pool(p)["profiles"]["worker"], workflow=".github/workflows/extra.lock.yml")),
    "added_pool": lambda p: p["pools"].update(other=copy.deepcopy(_pool(p))),
    "default_profile_moved": lambda p: _pool(p).update(default_profile="worker"),
}

CJS = """
const path = require("node:path");
const canonical = value => JSON.stringify(sort(value));
const sort = value => Array.isArray(value) ? value.map(sort)
  : value && typeof value === "object" ? Object.fromEntries(Object.keys(value).sort().map(k => [k, sort(value[k])]))
  : value;
const { preserved } = require(path.resolve(process.argv[1]));
const { installed, proposal } = JSON.parse(require("node:fs").readFileSync(0, "utf8"));
process.stdout.write(JSON.stringify(preserved(canonical, installed, proposal)));
"""


def cjs_preserved(installed: dict, proposal: dict) -> bool:
    result = subprocess.run(
        ["node", "-e", CJS, str(ROOT / "scripts/work_queue_policy.cjs")],
        input=json.dumps({"installed": installed, "proposal": proposal}),
        capture_output=True, text=True, check=True)
    return json.loads(result.stdout)


class TestCapacity(unittest.TestCase):
    def queue(self, claims: int, dispatches: int, *, released: int = 0) -> dict:
        p = projection()
        p["works"] = {f"w{i}": {"state": "available", "pool": "default"} for i in range(claims)}
        p["claims"] = {f"c{i}": {"state": "open", "work_id": f"w{i}", "dispatch_id": f"d{i}"}
                       for i in range(claims)}
        p["claims"]["done"] = {"state": "completed", "work_id": "w0"}
        p["dispatches"] = {f"d{i}": {"pool": "default", "released": i < released}
                           for i in range(dispatches)}
        return p

    def test_open_claims_and_unreleased_dispatches_count_against_the_limits(self):
        status = queue_policy.status(self.queue(3, 4, released=1), compiled())
        capacity = status["capacity"]
        self.assertEqual((capacity["logical"], capacity["native"]), (3, 3))
        self.assertEqual((capacity["logical_limit"], capacity["native_limit"]), (16, 16))
        self.assertFalse(capacity["blocked"])

    def test_the_queue_is_blocked_at_either_limit(self):
        self.assertTrue(queue_policy.status(self.queue(16, 16), compiled())["capacity"]["blocked"])
        self.assertTrue(queue_policy.status(self.queue(1, 16), compiled())["capacity"]["blocked"])
        self.assertFalse(queue_policy.status(self.queue(15, 15), compiled())["capacity"]["blocked"])

    def test_another_pool_is_not_counted(self):
        p = self.queue(16, 16)
        for item in [*p["works"].values(), *p["dispatches"].values()]:
            item["pool"] = "other"
        self.assertFalse(queue_policy.status(p, compiled())["capacity"]["blocked"])

    def test_the_installed_limits_are_the_ones_that_apply(self):
        p = self.queue(8, 8)
        p["policy"] = copy.deepcopy(compiled())
        _pool(p["policy"]).update(logical_limit=8, native_limit=8)
        capacity = queue_policy.status(p, compiled())["capacity"]
        self.assertTrue(capacity["blocked"])
        self.assertEqual(capacity["logical_limit"], 8)


class TestPolicyRecovery(unittest.TestCase):
    def setUp(self):
        self.policy = policy()
        self.record = waiting()
        self.failed = datetime.fromisoformat(self.record["pending_human_action"]["requested_at"])

    def recover(self, projection_, *, runs=(), now=None, pipeline=None):
        contributions = {"c": copy.deepcopy(self.record)}
        status = queue_policy.status(projection_, compiled()) if projection_ is not None else None
        launch, staged, report = reconcile.dispatch_failure_recovery(
            contributions, queue_policy=status, runs=list(runs),
            now=now or self.failed + timedelta(hours=2), policy=self.policy, pipeline=pipeline)
        return contributions["c"], launch, staged, report

    def test_the_stuck_record_is_re_armed_once_the_policy_is_reinstalled(self):
        record, launch, staged, report = self.recover(
            reinstalled(self.failed + timedelta(hours=1)))
        self.assertEqual(engine.state_key(record), "planning.idle")
        self.assertIsNone(record["pending_human_action"])
        self.assertEqual(record["revision"], self.record["revision"] + 1)
        self.assertEqual(launch, [])
        event = [r for kind, r in staged if kind == "events"]
        self.assertEqual([e["kind"] for e in event], ["rearm_dispatch"])
        self.assertEqual(event[0]["details"]["restarted"]["counter"], "dispatch_recovery")
        self.assertIn("re-armed", report[0]["decision"])

    def test_the_re_armed_task_gets_a_new_history_with_the_steering_of_the_wait(self):
        """The re-arm bumps the revision, so the task allocated after it has
        a new task id and its own history, built with the steering written
        while the dispatch waited; the history of the task that failed is
        not reused."""
        record, _launch, _staged, _report = self.recover(
            reinstalled(self.failed + timedelta(hours=1)))
        cid, generation = record["contribution_id"], int(record.get("generation", 0))
        failed_key = tasks.task_key(cid, generation, self.record["revision"], "planning")
        key = tasks.task_key(cid, generation, record["revision"], "planning")
        self.assertNotEqual(key, failed_key)
        allocated = copy.deepcopy(record)
        allocated["activity"] = "agent_running"
        allocated["active_task"] = {
            "dedupe_key": key, "task": "planning", "generation": generation,
            "revision": record["revision"], "attempt": 1, "requested_at": NOW,
            "deadline_at": NOW, "dispatched_run_id": None, "reason_ids": [],
            "feedback_evidence_ids": []}
        old = task_history.evidence_id(failed_key)
        snap = reconcile.Snapshot({"c": allocated}, {}, {}, {}, {old: {"kind": "work_history"}})
        out = reconcile.TickOutput(report={"controller": {"alerts": []}})
        written = {"source": "tracking_issue_comment", "id": 77, "author": "owner",
                   "author_id": 1001, "authority": True, "created_at": NOW,
                   "updated_at": NOW, "url": "u", "body": "Target the 2.x branch."}
        with unittest.mock.patch("collect.steering",
                                 return_value={"items": [written], "omitted": {}}):
            report = reconcile.task_histories(None, snap.contributions, out, snap,
                                              policy=self.policy, now=NOW,
                                              tracking_issues={}, skip=frozenset())
        self.assertEqual(report[0]["evidence_id"], task_history.evidence_id(key))
        [history] = [r for kind, r in out.staged if r.get("kind") == "work_history"]
        self.assertEqual([i["body"] for i in history["data"]["steering"]],
                         ["Target the 2.x branch."])

    def test_a_reinstall_before_the_failure_re_arms_nothing(self):
        record, _launch, staged, report = self.recover(
            reinstalled(self.failed - timedelta(minutes=1)))
        self.assertEqual(record, self.record)
        self.assertEqual(staged, [])
        self.assertIn("no Policy reinstall", report[0]["decision"])

    def test_a_paused_record_keeps_waiting(self):
        self.record.update(paused=True, paused_at=NOW, paused_by="human", paused_reason="hold")
        record, _launch, staged, _report = self.recover(
            reinstalled(self.failed + timedelta(hours=1)))
        self.assertEqual(staged, [])
        self.assertEqual(engine.state_key(record), "planning.waiting_human")

    def test_a_refused_policy_on_a_quiescent_queue_launches_the_dispatcher(self):
        now = self.failed + timedelta(hours=2)
        record, launch, staged, _report = self.recover(projection(), now=now)
        self.assertEqual(record, self.record)
        self.assertEqual(staged, [])
        self.assertEqual(launch, [{"type": "reinstall_queue_policy"}])
        recent = {"id": 1, "status": "completed",
                  "created_at": (now - timedelta(minutes=5)).isoformat()}
        self.assertEqual(self.recover(projection(), runs=[recent], now=now)[1], [])
        running = {"id": 2, "status": "in_progress",
                   "created_at": (now - timedelta(minutes=30)).isoformat()}
        self.assertEqual(self.recover(projection(), runs=[running], now=now)[1], [])
        # A run stuck for more than the hour dispatch recovery waits for does
        # not hold the reinstall forever.
        stuck = {"id": 3, "status": "in_progress",
                 "created_at": (now - timedelta(hours=5)).isoformat()}
        self.assertEqual(self.recover(projection(), runs=[stuck], now=now)[1],
                         [{"type": "reinstall_queue_policy"}])

    def test_a_changed_pipeline_re_arms_without_a_policy_reinstall(self):
        """A dispatch that failed for the dispatch path, whatever its cause,
        is re-armed once the pipeline code is not the version it failed at,
        and gives back what its allocation charged."""
        self.record["budget"] = dict(self.record["budget"], attempts_used=4)
        record, launch, staged, report = self.recover(None, pipeline="a" * 64)
        self.assertEqual(engine.state_key(record), "planning.idle")
        self.assertIsNone(record["pending_human_action"])
        self.assertEqual(launch, [])
        # A wait that records no credit gives back `task_total`, as every
        # allocation charges it.
        self.assertEqual(record["budget"]["attempts_used"], 3)
        [event] = [r for kind, r in staged if kind == "events"]
        self.assertEqual(event["kind"], "rearm_dispatch")
        self.assertEqual(event["cause"]["id"], "pipeline:" + "a" * 12)
        self.assertEqual(event["details"]["credited"], ["task_total"])
        self.assertEqual((event["details"]["cause"], event["details"]["automatic"],
                          event["details"]["pipeline_version"]),
                         ("pipeline_changed", True, "a" * 64))
        self.assertIsNone(event["details"]["failed_at_version"])
        self.assertIn("pipeline code changed", report[0]["decision"])

    def test_what_the_lost_allocation_charged_is_given_back(self):
        self.record["budget"] = dict(self.record["budget"], attempts_used=4,
                                     clusters={"build": 2, "test": 1})
        self.record["pending_human_action"]["credit"] = [
            "repair_attempts_cluster:build", "task_total", "dispatch_recovery"]
        record, _launch, staged, _report = self.recover(None, pipeline="a" * 64)
        self.assertEqual((record["budget"]["attempts_used"], record["budget"]["clusters"]),
                         (3, {"build": 1, "test": 1}))
        [event] = [r for kind, r in staged if kind == "events"]
        self.assertEqual(event["details"]["credited"],
                         ["repair_attempts_cluster:build", "task_total"])

    def test_a_wait_resumes_once_per_version_of_the_code(self):
        self.record["pending_human_action"]["pipeline_version"] = "a" * 64
        record, _launch, staged, report = self.recover(None, pipeline="a" * 64)
        self.assertEqual((record, staged), (self.record, []))
        self.assertIn("no change of the pipeline code", report[0]["decision"])
        # An unknown version of the code resumes nothing.
        self.assertEqual(self.recover(None, pipeline=None)[2], [])
        record, _launch, staged, _report = self.recover(None, pipeline="b" * 64)
        self.assertEqual(engine.state_key(record), "planning.idle")
        self.assertEqual(staged[-1][1]["details"]["failed_at_version"], "a" * 64)

    def test_a_paused_record_waits_for_a_change_of_the_code_too(self):
        self.record.update(paused=True, paused_at=NOW, paused_by="human", paused_reason="hold")
        record, _launch, staged, _report = self.recover(None, pipeline="a" * 64)
        self.assertEqual(staged, [])
        self.assertEqual(engine.state_key(record), "planning.waiting_human")

    def test_a_busy_queue_launches_nothing(self):
        p = projection()
        next(iter(p["works"].values()))["state"] = "available"
        self.assertEqual(self.recover(p)[1], [])


class TestDispatchWhilePolicyRefuses(unittest.TestCase):
    def setUp(self):
        self.record = contribution(phase="planning", activity="agent_running", revision=1)
        self.record["active_task"] = {
            "dedupe_key": "example--proj/12@1:planning", "task": "planning", "revision": 1,
            "attempt": 1, "requested_at": NOW, "deadline_at": "2026-11-19T12:00:00+00:00",
            "dispatched_run_id": None, "reason_ids": [], "generation": 0,
            "feedback_evidence_ids": []}
        self.runs = [{"id": n, "status": "completed", "conclusion": "failure",
                      "created_at": f"2026-11-18T12:0{n}:00Z"} for n in (1, 2, 3)]

    def recover(self, status):
        contributions = {"c": copy.deepcopy(self.record)}
        return reconcile.dispatch_recovery(
            contributions, runs=self.runs, queue_works={},
            now=datetime.fromisoformat("2026-11-18T13:00:00+00:00"), policy=policy(),
            queue_policy=status)

    def test_nothing_is_charged_while_the_queue_drains(self):
        p = projection()
        next(iter(p["works"].values()))["state"] = "available"
        relaunch, staged, report = self.recover(queue_policy.status(p, compiled()))
        self.assertEqual((relaunch, staged), ([], []))
        self.assertIn("waiting for the queue to drain", report[0]["decision"])

    def test_a_quiescent_queue_decides_as_before(self):
        _relaunch, staged, _report = self.recover(queue_policy.status(projection(), compiled()))
        self.assertEqual([r["kind"] for kind, r in staged if kind == "events"],
                         ["exhaust_recovery"])


class TestPlanSkipsAnUnboundRecord(unittest.TestCase):
    def test_a_task_file_that_is_not_the_works_never_blocks_another(self):
        """The dispatcher reads the task file of each task at the pinned
        commit: a task whose file is not its own is skipped and reported, and
        every other task is dispatched."""
        import task_file

        def requested(cid, issue):
            record = contribution(phase="planning", activity="agent_running", revision=1,
                                  contribution_id=cid)
            record["tracking_issue"] = {"id": issue, "number": issue}
            record["active_task"] = {
                "dedupe_key": f"{cid}@1:planning", "task": "planning", "revision": 1,
                "attempt": 1, "requested_at": NOW, "deadline_at": NOW,
                "dispatched_run_id": None, "reason_ids": [], "generation": 0,
                "feedback_evidence_ids": [], "tracking_issue": {"url": "https://x"}}
            return record
        ids = ("example--a/1", "example--b/2")
        records = {"a": requested(ids[0], 1), "b": requested(ids[1], 2)}
        recorded = {}
        for cid in ids:
            key = f"{cid}@1:planning"
            for eid in (task_history.evidence_id(key), task_file.evidence_id(key)):
                recorded[eid] = {}
        snapshot = type("S", (), {"contributions": records, "evidence": recorded})
        with tempfile.TemporaryDirectory() as directory, \
                unittest.mock.patch("reconcile.load_snapshot", return_value=(None, snapshot)), \
                unittest.mock.patch("subprocess.run", return_value=subprocess.CompletedProcess(
                    [], 0, stdout="c" * 40)), \
                unittest.mock.patch("builtins.print") as printed:
            out = Path(directory) / "plan.json"
            evidence = Path(directory) / ".state" / "evidence"
            evidence.mkdir(parents=True)
            for cid in ids:
                key = f"{cid}@1:planning"
                (evidence / f"{task_history.evidence_id(key)}.json").write_text("{}")
                # The file of the first task is another task's task file.
                owner = ids[1] if cid == ids[0] else cid
                (evidence / f"{task_file.evidence_id(key)}.json").write_text(json.dumps({
                    "kind": "task", "evidence_id": task_file.evidence_id(key),
                    "data": {"dedupe_key": f"{owner}@1:planning", "generation": 0,
                             "revision": 1, "task": "planning",
                             "contribution_id": owner}}))
            args = type("A", (), {"root": directory, "out": str(out), "control_repo_id": "1"})
            self.assertEqual(tasks.cmd_plan(args), 0)
            nodes = json.loads(out.read_text())["nodes"]
        self.assertEqual([n["payload"]["contribution_id"] for n in nodes], ["example--b/2"])
        self.assertEqual(nodes[0]["payload"]["task_file"]["ref"], "c" * 40)
        report = json.loads(printed.call_args.args[0])
        self.assertEqual([s["contribution"] for s in report["selected"]], ["example--b/2"])
        self.assertEqual(report["skipped"], [{
            "contribution": "example--a/1", "task": "planning",
            "reason": "the task file is not the task file of the requested task"}])


if __name__ == "__main__":
    unittest.main()
