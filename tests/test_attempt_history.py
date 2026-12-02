# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Every task receives everything known about the earlier attempts.

The report of every attempt is stored, whatever became of it, with its
patch; the history names every plan, carries the end of the log of the
failing CI jobs, and lists the files a task receives whole (every plan and
every report, never trimmed, and the newest logs)."""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

import ci_logs
import collect
import reconcile
import state
import task_history
import worker_report
from common import canonical_json
from tests import test_development_table as dev
from tests import test_late_results as late
from tests import test_task_history as th
from tests.helpers import NOW, SHA_A, SHA_B, policy
from tests.test_report_storage import events, fold, stored, with_report

POLICY = policy()
CID = th.CID
SERIES = ("From 1111111111111111111111111111111111111111 Mon Sep 17 00:00:00 2001\n"
          "Subject: [PATCH] build: add riscv64\n\n--- a/a\n+++ b/a\n@@ -1 +1 @@\n-x\n+y\n")


def series(text: str = SERIES) -> dict:
    return {"bytes": len(text.encode()), "sha256": hashlib.sha256(text.encode()).hexdigest(),
            "text": text}


def digest(evidence: dict[str, dict]):
    return lambda eid: hashlib.sha256(canonical_json(evidence[eid]).encode()).hexdigest()


def plan_evidence(eid: str, *, at: str, decision: str = "develop") -> dict:
    return {"schema_version": 1, "evidence_id": eid, "contribution_id": CID, "kind": "plan",
            "policy_version": "p", "collected_at": at, "summary": f"plan {eid}",
            "limitations": [], "data": {"proposal": {"decision": decision, "rationale": "why"}}}


def log_evidence(ci: dict, *, at: str, tail: str = "E   assert 1 == 2") -> dict:
    return {"schema_version": 1, "evidence_id": ci_logs.evidence_id(ci["evidence_id"]),
            "contribution_id": CID, "kind": "ci_log", "policy_version": "p", "collected_at": at,
            "summary": "log", "limitations": [ci_logs.NOTICE],
            "data": {"ci_evidence_id": ci["evidence_id"], "repository": "o/r",
                     "head": ci["ci"]["head_sha"], "run_id": 7, "run_attempt": 1,
                     "workflow": "ci.yml", "failing_jobs_not_read": 0,
                     "jobs": [{"job_id": 1, "name": "Build riscv64", "conclusion": "failure",
                               "bytes_read": 100, "complete": True, "truncated": False,
                               "tail": tail}]}}


class TestEveryReportIsStored(unittest.TestCase):
    def test_a_rejected_proposal_keeps_its_report_reason_and_patch(self):
        rec = dev.running()
        outcome = with_report(rec, dict(
            late.publication(rec, "rejected_validation"), reason="the series does not apply",
            proposal={"outcome": "patch", "operation": "push", "diagnosis": "d" * 5000,
                      "changed_files": ["a"], "expected_head": SHA_A},
            patch_series=series()))
        _new, staged = fold(rec, outcome)
        [event] = events(staged)
        [evidence] = stored(staged)
        self.assertEqual(event["kind"], "reject_patch_proposal")
        self.assertEqual(event["details"]["report_evidence_id"], evidence["evidence_id"])
        data = evidence["data"]
        self.assertEqual(data["verb"], "reject_patch_proposal")
        self.assertEqual(data["result_status"], "rejected")
        self.assertEqual(data["check"], {"stage": "validation",
                                         "reason": "the series does not apply"})
        self.assertIsNone(data["head_after"])
        self.assertEqual(data["patch"]["kind"], "proposal")
        self.assertEqual(data["patch"]["proposal"]["changed_files"], ["a"])
        self.assertIn("[truncated:", data["patch"]["proposal"]["diagnosis"])
        self.assertEqual(data["patch"]["series"]["sha256"], series()["sha256"])
        self.assertIn("+y", data["patch"]["series"]["text"])
        self.assertFalse(data["patch"]["series"]["truncated"])
        self.assertEqual(data["report"]["summary"], outcome["worker_report"]["summary"])

    def test_a_result_nothing_accepted_never_fails_over_its_report(self):
        rec = dev.running()
        outcome = dict(late.publication(rec, "rejected_validation"), worker_report=b"not json")
        outcome["task"] = dict(outcome["task"], task="development_repair",
                               context={"history": {"sha256": "0" * 64}})
        _new, staged = fold(rec, outcome)
        [evidence] = stored(staged)
        self.assertIn("No report of this task was stored", evidence["data"]["report"]["summary"])
        self.assertEqual(evidence["data"]["check"]["stage"], "validation")

    def test_an_unusable_result_keeps_its_report(self):
        rec = dev.running()
        outcome = with_report(rec, dict(late.publication(rec, "push_failed"),
                                        patch_series=series()))
        outcome["branch_head"] = SHA_A
        _new, staged = fold(rec, outcome)
        [evidence] = stored(staged)
        self.assertEqual(evidence["data"]["verb"], "allocate_task_retry")
        self.assertEqual(evidence["data"]["patch"]["kind"], "proposal")
        kinds = [e["kind"] for e in events(staged)]
        self.assertEqual(len(kinds), 1)

    def test_a_pushed_result_records_its_commit_range(self):
        rec = dev.running()
        _new, staged = fold(rec, with_report(rec, dev.pushed(rec)))
        [evidence] = stored(staged)
        self.assertEqual(evidence["data"]["patch"],
                         {"kind": "pushed", "base": SHA_A, "head": SHA_B})

    def test_a_pushed_head_the_branch_does_not_hold_keeps_its_series(self):
        outcome = {"status": "pushed", "head": SHA_B, "task": {"expected_head": SHA_A},
                   "proposal": {"diagnosis": "d"}, "patch_series": series()}
        patch = worker_report.patch(outcome, "allocate_task_retry")
        self.assertEqual((patch["kind"], patch["base"], patch["head"], patch["branch_moved"]),
                         ("pushed", SHA_A, SHA_B, True))
        self.assertEqual(patch["proposal"], {"diagnosis": "d"})
        self.assertEqual(patch["series"]["sha256"], series()["sha256"])
        shown = task_history._patch_entry(patch)
        self.assertEqual((shown["kind"], shown["series"]["sha256"]),
                         ("pushed", series()["sha256"]))

    def test_a_late_result_that_pushed_nothing_keeps_its_report(self):
        rec = late.running("development")
        pub = with_report(rec, late.publication(rec, "rejected_validation"))
        pub["task"]["revision"] = rec["revision"] + 5
        details: dict = {}
        [(kind, evidence)] = reconcile.late_report_evidence(
            rec, pub, now=NOW, policy=POLICY, known={}, details=details)
        self.assertEqual(kind, "evidence")
        self.assertEqual(evidence["data"]["verb"], "record_late_effect")
        self.assertEqual(details["report_evidence_id"], evidence["evidence_id"])
        self.assertEqual(reconcile.late_report_evidence(
            rec, pub, now=NOW, policy=POLICY, known={evidence["evidence_id"]: evidence},
            details={}), [])

    def test_a_rejected_plan_records_why(self):
        rec = late.running("planning")
        pub = late.publication(rec, "planning_without_plan")
        pub["task"]["task"] = "planning"
        _new, staged = reconcile.apply_publication(rec, pub, now=NOW, policy=POLICY,
                                                   worker_run_id="555")
        [evidence] = stored(staged)
        self.assertEqual(evidence["data"]["verb"], "reject_plan")
        self.assertEqual(evidence["data"]["check"]["reason"], "the Result has no plan")
        self.assertEqual(evidence["data"]["work"]["task"], "planning")

    def test_the_series_of_a_publication_is_read_bounded(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp) / "555"
            run.mkdir()
            (run / "outcome.json").write_text(json.dumps({"status": "rejected"}))
            big = SERIES + "+" + "z" * (6 * worker_report.MAX_SERIES_BYTES)
            (run / "patches.mbox").write_text(big)
            [outcome] = reconcile._publication_outcomes(tmp)
        kept = outcome["patch_series"]
        self.assertEqual(kept["bytes"], len(big))
        self.assertEqual(kept["sha256"], hashlib.sha256(big.encode()).hexdigest())
        patch = worker_report.patch(outcome, "reject_patch_proposal")
        self.assertTrue(patch["series"]["truncated"])
        self.assertLessEqual(len(canonical_json(patch["series"]["text"]).encode()),
                             worker_report.MAX_SERIES_BYTES + 200)

    def test_a_missing_or_linked_series_is_not_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(worker_report.read_series(Path(tmp) / "patches.mbox"))
            (Path(tmp) / "real").write_text(SERIES)
            (Path(tmp) / "patches.mbox").symlink_to(Path(tmp) / "real")
            self.assertIsNone(worker_report.read_series(Path(tmp) / "patches.mbox"))

    def test_bounded_text_keeps_the_end_of_a_log(self):
        text = "\n".join(f"line {i}" for i in range(20000)) + "\nFAILED the last line"
        kept = worker_report.bounded(text, 1024, tail=True)
        self.assertTrue(kept.endswith("FAILED the last line"))
        self.assertTrue(kept.startswith("[truncated: "))
        self.assertLessEqual(len(json.dumps(kept).encode()), 1024 + 100)
        self.assertEqual(worker_report.bounded("short", 1024, tail=True), "short")
        token = "ghp_" + "a" * 36
        self.assertNotIn(token, worker_report.bounded(f"x {token} y" * 500, 1024, tail=True))


class FakeLogs:
    """A client whose job logs are ``logs``: bytes, or the status of a failure."""

    def __init__(self, logs: dict):
        self.logs, self.requested = logs, []

    def get_tail(self, path, *, tail_bytes, max_bytes=0):
        self.requested.append(path)
        log = self.logs[int(path.split("/")[-2])]
        if isinstance(log, int):
            raise collect.CollectError(f"GET {path}: HTTP {log}", status=log)
        return log[-tail_bytes:], len(log), True


class TestCiLogs(unittest.TestCase):
    def ci(self, eid="ci-1", at="2026-11-20T10:00:00+00:00", failing="Build riscv64"):
        return th.ci_evidence(eid, SHA_B, at=at, failing=failing)

    def test_the_end_of_each_failing_log_is_recorded_once(self):
        ci = self.ci()
        api = FakeLogs({1: b"setup\n" * 50000 + b"E   assert 1 == 2\n"})
        evidence = {ci["evidence_id"]: ci}
        [record], report = ci_logs.collect_new(api, CID, evidence, policy=POLICY, now=NOW)
        self.assertEqual(report, {"unread": 0, "deferred": 0})
        self.assertEqual(api.requested, ["/repos/riseproject-upstreaming/proj/actions/jobs/1/logs"])
        [job] = record["data"]["jobs"]
        self.assertTrue(job["tail"].endswith("E   assert 1 == 2\n"))
        self.assertTrue(job["truncated"])
        self.assertLessEqual(len(canonical_json(job["tail"]).encode()),
                             ci_logs.TAIL_BYTES + 200)
        self.assertEqual(record["data"]["ci_evidence_id"], "ci-1")
        state.find_secrets(canonical_json(record))
        evidence[record["evidence_id"]] = record
        again, _report = ci_logs.collect_new(api, CID, evidence, policy=POLICY, now=NOW)
        self.assertEqual(again, [])

    def test_a_passing_run_has_no_log(self):
        ci = th.ci_evidence("ci-1", SHA_B, at=NOW, failing=None)
        records, _report = ci_logs.collect_new(FakeLogs({}), CID, {"ci-1": ci}, policy=POLICY,
                                               now=NOW)
        self.assertEqual(records, [])

    def test_an_expired_log_is_recorded_as_unavailable_and_a_failed_read_is_retried(self):
        ci = self.ci()
        [record], _report = ci_logs.collect_new(FakeLogs({1: 410}), CID, {"ci-1": ci},
                                                policy=POLICY, now=NOW)
        self.assertEqual(record["data"]["jobs"][0]["unavailable"], "HTTP 410")
        records, report = ci_logs.collect_new(FakeLogs({1: 502}), CID, {"ci-1": ci},
                                              policy=POLICY, now=NOW)
        self.assertEqual((records, report), ([], {"unread": 1, "deferred": 0}))

    def test_a_404_is_retried_and_recorded_as_unavailable_only_when_final(self):
        ci = self.ci()
        records, report = ci_logs.collect_new(FakeLogs({1: 404}), CID, {"ci-1": ci},
                                              policy=POLICY, now=NOW)
        self.assertEqual((records, report), ([], {"unread": 1, "deferred": 0}))
        [record], _report = ci_logs.collect_new(FakeLogs({1: 404}), CID, {"ci-1": ci},
                                                policy=POLICY, now=NOW, final="ci-1")
        self.assertEqual(record["data"]["jobs"][0]["unavailable"], "HTTP 404")

    def test_the_newest_runs_are_read_first_and_the_rest_deferred(self):
        runs = {f"ci-{i}": self.ci(f"ci-{i}", at=f"2026-11-2{i}T10:00:00+00:00")
                for i in range(5)}
        records, report = ci_logs.collect_new(FakeLogs({1: b"x"}), CID, runs, policy=POLICY,
                                              now=NOW)
        self.assertEqual([r["data"]["ci_evidence_id"] for r in records],
                         ["ci-4", "ci-3", "ci-2"])
        self.assertEqual(report["deferred"], 2)

    def test_a_client_without_logs_defers_every_run(self):
        records, report = ci_logs.collect_new(object(), CID, {"ci-1": self.ci()}, policy=POLICY,
                                              now=NOW)
        self.assertEqual((records, report), ([], {"unread": 0, "deferred": 1}))

    def test_the_log_text_is_redacted(self):
        token = "ghp_" + "b" * 36
        api = FakeLogs({1: f"export TOKEN={token}\nFAILED\n".encode()})
        [record], _report = ci_logs.collect_new(api, CID, {"ci-1": self.ci()}, policy=POLICY,
                                                now=NOW)
        self.assertNotIn(token, canonical_json(record))


class TestHistory(unittest.TestCase):
    def evidence(self) -> dict[str, dict]:
        ci = th.ci_evidence("ci-1", SHA_B, at="2026-11-20T11:00:00+00:00")
        rejected = th.report_evidence("report-2", at="2026-11-20T12:00:00+00:00",
                                      head_after=None)
        rejected["data"].update(
            verb="reject_patch_proposal", result_status="rejected",
            check={"stage": "validation", "reason": "does not apply"},
            patch={"kind": "proposal", "proposal": {"diagnosis": "d", "changed_files": ["a"]},
                   "series": dict(series(), truncated=False)})
        records = [
            plan_evidence("plan-1", at="2026-11-19T10:00:00+00:00"),
            th.report_evidence("report-1", at="2026-11-20T10:00:00+00:00"),
            ci, log_evidence(ci, at="2026-11-20T11:30:00+00:00"), rejected,
            plan_evidence("plan-2", at="2026-11-21T10:00:00+00:00"),
        ]
        return {r["evidence_id"]: r for r in records}

    def build(self, evidence, record=None, work=None):
        record = record or dict(th.record(), plan_evidence_id="plan-2")
        return task_history.build(record, work or th.WORK, evidence, policy=POLICY,
                                  now=NOW)["data"]

    def test_every_plan_report_patch_and_log_is_in_the_history(self):
        evidence = self.evidence()
        doc = self.build(evidence)
        self.assertEqual([(p["evidence_id"], p["current"]) for p in doc["plans"]],
                         [("plan-1", False), ("plan-2", True)])
        reports = {t["evidence_id"]: t for t in doc["timeline"] if t["kind"] == "worker_report"}
        self.assertEqual(set(reports), {"report-1", "report-2"})
        self.assertEqual(reports["report-2"]["check"]["reason"], "does not apply")
        self.assertEqual(reports["report-2"]["result_status"], "rejected")
        self.assertEqual(reports["report-2"]["patch"]["series"]["sha256"], series()["sha256"])
        self.assertNotIn("+y", canonical_json(reports["report-2"]["patch"]))
        [ci] = [t for t in doc["timeline"] if t["kind"] == "ci"]
        self.assertEqual(ci["log"]["jobs"][0]["tail"], "E   assert 1 == 2")
        self.assertEqual(ci["log"]["evidence_id"], ci_logs.evidence_id("ci-1"))
        # Every record the history was built from is named, and none is cut.
        self.assertEqual(set(doc["sources"]), set(evidence))
        self.assertNotIn("files", doc)

    def test_the_planner_of_a_refresh_receives_the_earlier_generations(self):
        evidence = self.evidence()
        items = [th.steer(i, f"comment {i}", at=f"2026-11-1{i}T10:00:00+00:00")
                 for i in range(1, 6)]
        evidence["steering-1"] = th.steering_evidence("steering-1", items[:3],
                                                      at="2026-11-19T10:00:00+00:00")
        evidence["steering-2"] = th.steering_evidence("steering-2", items[3:],
                                                      at="2026-11-22T10:00:00+00:00")
        record = dict(th.record(), generation=1, plan_evidence_id=None)
        work = {"dedupe_key": f"{CID}@g1.r9:planning", "task": "planning", "generation": 1,
                "revision": 9}
        doc = self.build(evidence, record, work)
        # Every comment of an authorized account, whatever its generation.
        self.assertEqual([i["body"] for i in doc["steering"]],
                         [f"comment {i}" for i in range(1, 6)])
        self.assertEqual(len(doc["plans"]), 2)
        self.assertEqual({t["generation"] for t in doc["timeline"]
                          if t["kind"] == "worker_report"}, {0})


if __name__ == "__main__":
    unittest.main()
