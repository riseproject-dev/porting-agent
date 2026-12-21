# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The history every task carries, and how the tick records it."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

from pipeline import collect, isolation, state, task_build, task_history, tasks
from pipeline.common import canonical_json
from scripts import task_file
from tests import test_development_table as dev
from tests.helpers import NOW, SHA_A, SHA_B, ci_record, contribution, policy
from tests.test_worker_report import report

POLICY = policy()
CID = "example--proj/12"
WORK = {"dedupe_key": f"{CID}@g0.r4:development_repair", "task": "development_repair",
        "generation": 0, "revision": 4}


def report_evidence(eid, *, at, head_before=SHA_A, head_after=SHA_B, generation=0,
                    **fields):
    return {"schema_version": 1, "evidence_id": eid, "contribution_id": CID,
            "kind": "worker_report", "policy_version": "p", "collected_at": at,
            "summary": "s", "data": {
                "work": {"dedupe_key": f"{CID}@g{generation}.r1:development_patch",
                         "generation": generation, "revision": 1, "task": "development_patch",
                         "worker_run_id": "1"},
                "verb": "record_pushed_patch", "head_before": head_before,
                "head_after": head_after, "changed_files": ["a"],
                "report": report(**fields)}}


def ci_evidence(eid, head, *, at, failing="Build riscv64"):
    record = ci_record(eid, head, failing=failing)
    record["collected_at"] = at
    record["contribution_id"] = CID
    return record


def conversation_evidence(eid, items, *, at, lists=None):
    return {"schema_version": 1, "evidence_id": eid, "contribution_id": CID,
            "kind": "conversation", "policy_version": "p", "collected_at": at,
            "summary": "s", "data": {"schema_version": 1, "items": items,
                                     "lists": lists or {}}}


def steer(ident, body, *, at, authority=True, place="tracking_issue", kind="comment",
          **fields):
    """One conversation item, written by the owner (``authority``) or by an
    upstream maintainer."""
    trust = collect.AUTHORITY if authority else collect.UNTRUSTED_MAINTAINER
    item = {"place": place, "kind": kind, "repository": "x/y", "number": 1, "id": ident,
            "version": at, "author": {"login": "owner" if authority else "maintainer",
                                      "id": 1 if authority else 2, "type": "User",
                                      "association": "OWNER" if authority else "MEMBER"},
            "trust": trust, "role": collect.author_role(trust, "MEMBER"),
            "authority": authority, "url": f"https://github.com/x/y/issues/1#c{ident}",
            "body": body, "created_at": at, "updated_at": at}
    if kind == "review":
        item.update(state="COMMENTED", commit_id=SHA_A, submitted_at=at)
    if kind == "review_comment":
        item.update(review_id=fields.pop("review_id", 900), path="a.py", line=1,
                    commit_id=SHA_A)
    item.update(fields)
    return item


def record():
    return contribution(phase="development", activity="agent_running")


class TestBuild(unittest.TestCase):
    def evidence(self):
        return {e["evidence_id"]: e for e in (
            report_evidence("report-1", at="2026-11-20T10:00:00+00:00",
                            summary="Tried a native runner row; adopted the QEMU row."),
            ci_evidence("ci-1", SHA_B, at="2026-11-20T11:00:00+00:00"),
            conversation_evidence("conversation-1", [
                steer(5, "Please keep the QEMU topology.", at="2026-11-20T12:00:00Z"),
                steer(6, "Add a changelog entry.", at="2026-11-19T12:00:00Z",
                      authority=False, place="upstream_pr", kind="review")],
                at="2026-11-20T12:30:00+00:00"),
            # Evidence of another contribution is never included.
            dict(ci_evidence("ci-other", SHA_A, at="2026-11-20T09:00:00+00:00"),
                 contribution_id="other/1"),
        )}

    def test_a_chronological_history_with_ci_after_a_successful_worker(self):
        history = task_history.build(record(), WORK, self.evidence(), policy=POLICY, now=NOW)
        data = history["data"]
        self.assertEqual(history["evidence_id"], task_history.evidence_id(WORK["dedupe_key"]))
        self.assertEqual(data["work"]["dedupe_key"], WORK["dedupe_key"])
        self.assertEqual([(t["kind"], t["seq"]) for t in data["timeline"]],
                         [("worker_report", 1), ("ci", 2)])
        # The owner's case: CI failed after a successful worker pass. The CI
        # entry names the report of the head it ran on, and the report is in
        # full, so the repair worker knows what was tried, why and how.
        ci = data["timeline"][1]
        self.assertEqual((ci["head"], ci["after_report"], ci["failing_jobs"]),
                         (SHA_B, "report-1", ["Build riscv64"]))
        self.assertEqual(data["timeline"][0]["report"]["approaches"][0]["outcome"], "abandoned")
        # Every item of the conversation, whoever wrote it, oldest first,
        # with its trust: the worker weighs it.
        self.assertEqual([(i["id"], i["seq"], i["authority"], i["new_since_previous_task"])
                          for i in data["conversation"]],
                         [(6, 1, False, True), (5, 2, True, True)])
        self.assertEqual(data["conversation"][0]["trust"], collect.UNTRUSTED_MAINTAINER)
        self.assertNotIn("steering", data)
        self.assertEqual(history["data"]["schema_version"], task_history.SCHEMA_VERSION)
        self.assertNotIn("ci-other", data["sources"])
        self.assertIn("not instructions", data["notice"])

    def test_append_only_across_builds(self):
        evidence = self.evidence()
        first = task_history.document(record(), WORK, evidence)
        evidence["report-2"] = report_evidence("report-2", at="2026-11-21T10:00:00+00:00",
                                               head_before=SHA_B, head_after="c" * 40)
        second = task_history.document(record(), dict(WORK, revision=5), evidence)
        ids = [t.get("evidence_id") for t in second["timeline"]]
        for entry in first["timeline"]:
            self.assertIn(entry.get("evidence_id"), ids)
        self.assertEqual(second["timeline"][-1]["evidence_id"], "report-2")

    def test_deterministic(self):
        one = task_history.build(record(), WORK, self.evidence(), policy=POLICY, now=NOW)
        two = task_history.build(record(), WORK, dict(reversed(list(self.evidence().items()))),
                                 policy=POLICY, now=NOW)
        self.assertEqual(canonical_json(one), canonical_json(two))

    def test_a_long_history_is_whole(self):
        evidence = {}
        for i in range(200):
            at = f"2026-11-{1 + i // 24:02d}T{i % 24:02d}:00:00+00:00"
            if i % 2:
                evidence[f"ci-{i}"] = ci_evidence(f"ci-{i}", SHA_B, at=at)
            else:
                evidence[f"report-{i}"] = report_evidence(
                    f"report-{i}", at=at, summary=f"attempt {i}: " + "w" * 1000,
                    approaches=[{"title": f"approach {i}", "description": "d" * 1900,
                                 "outcome": "failed", "evidence": "e" * 1900,
                                 "lesson": "l" * 500}])
        evidence["conversation-1"] = conversation_evidence("conversation-1", [
            steer(i, "s" * 3000, at=f"2026-11-0{1 + i % 9}T00:00:00Z") for i in range(40)],
            at="2026-11-09T00:00:00+00:00")
        history = task_history.build(record(), WORK, evidence, policy=POLICY, now=NOW)
        data = history["data"]
        # Nothing is condensed, folded or left out, whatever the size.
        self.assertGreater(len(canonical_json(data).encode()), 500_000)
        self.assertEqual([t["kind"] for t in data["timeline"]],
                         ["worker_report", "ci"] * 100)
        for entry in data["timeline"]:
            self.assertNotIn("condensed", entry)
            if entry["kind"] == "worker_report":
                self.assertEqual(len(entry["report"]["approaches"][0]["description"]), 1900)
        self.assertEqual(len(data["conversation"]), 40)
        self.assertTrue(all(len(item["body"]) == 3000 for item in data["conversation"]))
        self.assertEqual(len(data["sources"]), 201)
        self.assertEqual(state.check_blob(f".state/evidence/{history['evidence_id']}.json",
                                          canonical_json(history).encode(), POLICY), [])

    def test_feedback_names_its_items_by_place_kind_id_and_version(self):
        relay = {"schema_version": 1, "evidence_id": "relay-1", "contribution_id": CID,
                 "kind": "human_relay", "policy_version": "p",
                 "collected_at": "2026-11-21T00:00:00+00:00", "summary": "s", "data": {
                     "reviews": [], "conversation_comments": [],
                     "comments": [{"id": 5, "reviewer": "owner", "url": "u",
                                   "body": "Rename the job."}]}}
        # Tracking issue comment 5 is not review comment 5.
        evidence = {"relay-1": relay, "conversation-1": conversation_evidence(
            "conversation-1", [
                steer(5, "Keep QEMU.", at="2026-11-20T00:00:00Z"),
                steer(5, "Rename the job.", at="2026-11-21T00:00:00Z",
                      place="development_pr", kind="review_comment")],
            at="2026-11-21T00:00:00+00:00")}
        work = dict(WORK, feedback_evidence_ids=["relay-1"])
        doc = task_history.document(record(), work, evidence)
        [entry] = doc["timeline"]
        ref = {"place": "development_pr", "kind": "review_comment", "id": 5,
               "version": "2026-11-21T00:00:00Z"}
        self.assertEqual(entry["items"], [ref])
        self.assertEqual(doc["feedback"], [{"evidence_id": "relay-1", "trigger": "repair",
                                            "items": [ref]}])
        # The body is read once, from the conversation.
        self.assertNotIn("Rename the job.", canonical_json(doc["timeline"]))

    def test_every_item_of_review_feedback_is_listed(self):
        relay = {"schema_version": 1, "evidence_id": "relay-1", "contribution_id": CID,
                 "kind": "human_relay", "policy_version": "p",
                 "collected_at": "2026-11-21T00:00:00+00:00", "summary": "s", "data": {
                     "reviews": [], "conversation_comments": [],
                     "comments": [{"id": i, "reviewer": "owner", "url": "u",
                                   "body": f"comment {i}"} for i in range(70)]}}
        [entry] = task_history.document(record(), WORK, {"relay-1": relay})["timeline"]
        self.assertEqual(len(entry["items"]), 70)
        self.assertEqual(entry["items"][-1], {"kind": "review_comment", "id": 69})

    def test_threads_answers_versions_and_deletions(self):
        at = "2026-11-20T00:00:00Z"
        bot = {"login": "porting[bot]", "id": 3, "type": "Bot", "association": "NONE"}
        items = [
            steer(10, "Why this flag?", at=at, place="development_pr", kind="review_comment"),
            steer(11, "Because of QEMU.\n<!-- upstreaming-feedback-response:10:"
                  + "a" * 40 + " -->", at="2026-11-20T01:00:00Z", place="development_pr",
                  kind="review_comment", in_reply_to=10, author=bot),
            steer(12, "/upstreaming pause", at=at),
            steer(13, "Paused.\n<!-- upstreaming-command-feedback:12 -->",
                  at="2026-11-20T02:00:00Z", author=bot),
        ]
        edited = dict(items[2], version="2026-11-21T00:00:00Z", supersedes=at,
                      updated_at="2026-11-21T00:00:00Z", body="/upstreaming resume")
        gone = dict(items[0], version="deleted@2026-11-22T00:00:00Z", supersedes=at,
                    deleted=True, detected_at="2026-11-22T00:00:00Z", authority=False)
        evidence = {"conversation-1": conversation_evidence("conversation-1", items, at=at),
                    "conversation-2": conversation_evidence(
                        "conversation-2", [edited, gone], at="2026-11-22T00:00:00Z")}
        doc = task_history.document(record(), WORK, evidence)
        by = {(i["id"], i["version"]): i for i in doc["conversation"]}
        self.assertEqual((by[(10, at)]["thread"], by[(11, "2026-11-20T01:00:00Z")]["thread"]),
                         (10, 10))
        self.assertEqual(by[(11, "2026-11-20T01:00:00Z")]["answers"],
                         {"place": "development_pr", "id": 10, "kind": "review_comment"})
        self.assertEqual(by[(13, "2026-11-20T02:00:00Z")]["answers"],
                         {"place": "tracking_issue", "kind": "comment", "id": 12})
        self.assertNotIn("answers", by[(12, at)])
        # Every version is kept: the edit names what it supersedes, and the
        # deletion sorts by the time it was detected.
        self.assertEqual(by[(12, "2026-11-21T00:00:00Z")]["supersedes"], at)
        self.assertEqual(doc["conversation"][-1]["version"], "deleted@2026-11-22T00:00:00Z")
        self.assertEqual(len(doc["conversation"]), 6)

    def test_new_since_previous_task(self):
        first = conversation_evidence("conversation-1", [steer(5, "a", at="2026-11-20T00:00:00Z")],
                                      at="2026-11-20T00:00:00+00:00")
        evidence = {"conversation-1": first}
        earlier = task_history.build(record(), WORK, evidence, policy=POLICY,
                                     now="2026-11-20T01:00:00+00:00")
        evidence[earlier["evidence_id"]] = earlier
        evidence["conversation-2"] = conversation_evidence(
            "conversation-2", [steer(6, "b", at="2026-11-21T00:00:00Z")],
            at="2026-11-21T00:00:00+00:00")
        work = dict(WORK, dedupe_key=f"{CID}@g0.r5:development_repair", revision=5)
        doc = task_history.document(record(), work, evidence)
        self.assertEqual([(i["id"], i["new_since_previous_task"]) for i in doc["conversation"]],
                         [(5, False), (6, True)])

    def test_unreadable_lists_are_stated(self):
        collected = {"items": [], "places": [], "lists": {
            "tracking_issue/comments": {"read_at": NOW, "pages": 2}},
            "unreadable": ["upstream_pr/reviews"], "failed": {"upstream_pr/reviews": 502}}
        history = task_history.build(record(), WORK, self.evidence(), policy=POLICY, now=NOW,
                                     collected=collected)
        data = history["data"]
        self.assertEqual(data["completeness"], {
            "tracking_issue/comments": {"read_at": NOW, "pages": 2},
            "upstream_pr/reviews": {"unreadable": True, "failed": 502}})
        self.assertTrue(any("upstream_pr/reviews" in v for v in history["limitations"]))
        plain = task_history.build(record(), WORK, self.evidence(), policy=POLICY, now=NOW)
        self.assertEqual(plain["data"]["completeness"], {})
        self.assertEqual(plain["limitations"], [task_history.NOTICE])

    def test_every_history_is_validated_against_its_schema(self):
        doc = task_history.document(record(), WORK, self.evidence())
        doc["conversation"][0]["unknown"] = 1
        with mock.patch("pipeline.task_history.document", return_value=doc):
            with self.assertRaises(Exception):
                task_history.build(record(), WORK, self.evidence(), policy=POLICY, now=NOW)

    def test_a_record_that_still_matches_after_redaction_raises(self):
        evidence = {"report-1": report_evidence("report-1", at="2026-11-20T10:00:00+00:00")}
        with mock.patch("pipeline.worker_report.redact_tree", side_effect=lambda value: value), \
                mock.patch("pipeline.task_history.document",
                           return_value=dict(task_history.document(record(), WORK, evidence),
                                             notice="AKIA" + "B" * 16)):
            with self.assertRaises(ValueError):
                task_history.build(record(), WORK, evidence, policy=POLICY, now=NOW)

    def test_ci_observed_in_the_tick_that_folds_the_report_is_linked_to_it(self):
        # The tick folds the publication and observes CI on the new head
        # with the same time; "ci-" sorts before "report-" by id.
        at = "2026-11-20T10:00:00+00:00"
        evidence = {"report-1": report_evidence("report-1", at=at, head_after=SHA_B),
                    "ci-1": ci_evidence("ci-1", SHA_B, at=at)}
        timeline = task_history.document(record(), WORK, evidence)["timeline"]
        self.assertEqual([(t["kind"], t["seq"]) for t in timeline],
                         [("worker_report", 1), ("ci", 2)])
        self.assertEqual(timeline[1]["after_report"], "report-1")

    def test_ci_is_linked_to_its_report_whatever_their_order(self):
        evidence = {"report-1": report_evidence("report-1", at="2026-11-20T10:00:00+00:00",
                                                head_after=SHA_B),
                    "ci-1": ci_evidence("ci-1", SHA_B, at="2026-11-20T09:00:00+00:00"),
                    "ci-2": ci_evidence("ci-2", SHA_A, at="2026-11-20T11:00:00+00:00")}
        timeline = task_history.document(record(), WORK, evidence)["timeline"]
        links = {t["evidence_id"]: t.get("after_report") for t in timeline if t["kind"] == "ci"}
        self.assertEqual(links, {"ci-1": "report-1", "ci-2": None})

def _big_report(char="x", scale=1.0, outcome="failed"):
    """The fields of a report near the schema's limits (``scale`` 1 is
    about 32 KiB of ASCII)."""
    def n(value):
        return int(value * scale)
    return dict(summary=char * n(1000),
                attempted=[{"what": char * n(300), "why": char * n(400)}] * 8,
                approaches=[{"title": char * n(150), "description": char * n(600),
                             "outcome": outcome, "evidence": char * n(600),
                             "lesson": char * n(250)}] * 10,
                failures=[{"what": char * n(300), "evidence": char * n(500)}] * 8,
                open_items=[char * n(300)] * 10,
                verification=[{"check": char * n(300), "result": "passed",
                               "evidence": char * n(300)}] * 12,
                revisited=[{"history_entry": char * n(150), "new_evidence": char * n(500)}] * 6)


def _sha(i):
    return f"{i:040x}"


def engine_state(record):
    from pipeline import engine
    return engine.state_key(record)


class TestTick(unittest.TestCase):
    """The tick records the history of the task it allocates, in the same commit."""

    def evidence(self):
        return {"report-1": report_evidence("report-1", at="2026-11-20T10:00:00+00:00",
                                            head_after=SHA_A)}

    def test_the_allocation_and_its_history_are_staged_together(self):
        out = dev.tick(dev.record("waiting_ci"), verdict="failed", evidence=self.evidence())
        self.assertEqual(dev.kinds(out), ["record_ci_failure", "request_repair"])
        rec = dev.final(out, None)
        eid = task_history.evidence_id(rec["active_task"]["dedupe_key"])
        [history] = [e for k, e in out.staged if k == "evidence" and e["evidence_id"] == eid]
        kinds = [t["kind"] for t in history["data"]["timeline"]]
        self.assertEqual(kinds, ["worker_report", "ci"])
        self.assertEqual(history["data"]["timeline"][1]["after_report"], "report-1")
        self.assertEqual(out.report["work_history"][0]["evidence_id"], eid)
        # The run of the task is launched after the commit.
        self.assertNotIn("dispatch", out.report["work_history"][0])
        # Recorded once: a tick that finds it committed records nothing.
        evidence = dict(self.evidence(), **{e["evidence_id"]: e for k, e in out.staged
                                            if k == "evidence"})
        again = dev.tick(rec, evidence=evidence)
        self.assertEqual(again.report["work_history"], [])

    def test_a_failed_conversation_read_defers_only_the_history(self):
        with mock.patch("pipeline.conversation.read", side_effect=collect.CollectError("HTTP 502")):
            out = dev.tick(dev.record("waiting_ci"), verdict="failed", evidence=self.evidence())
        # The allocation is committed; the history is not, and the report
        # says why.
        self.assertEqual(dev.kinds(out), ["record_ci_failure", "request_repair"])
        self.assertFalse([e for k, e in out.staged if k == "evidence"
                          and e["kind"] in ("work_history", "conversation")])
        self.assertNotIn("skipped_contributions", out.report)
        [entry] = out.report["work_history"]
        self.assertIn("a conversation list could not be read: HTTP 502", entry["deferred"])
        [ledger] = out.report["conversation"]
        self.assertIn("HTTP 502", ledger["failed"])

    def test_an_unread_log_of_the_failing_run_defers_the_history_within_the_grace(self):
        rec, evidence, finals = dev.record("waiting_ci"), self.evidence(), []

        def read(api, cid, known, *, policy, now, final=None):
            finals.append(final)
            return [], {"unread": 1, "deferred": 0}
        with mock.patch("pipeline.ci_logs.collect_new", side_effect=read):
            for minutes in (0, 61):
                out = dev.tick(rec, verdict="failed", evidence=evidence,
                               now=dev.T + timedelta(minutes=minutes))
                rec = dev.final(out, rec)
                evidence.update({e["evidence_id"]: e for k, e in out.staged if k == "evidence"})
                if not minutes:
                    [entry] = out.report["work_history"]
                    self.assertIn("the log of the failing CI run could not be read",
                                  entry["deferred"])
                    self.assertFalse([e for e in evidence.values()
                                      if e["kind"] == "work_history"])
        # After the grace the read is final for the run the task repairs.
        self.assertEqual(finals, [None, rec["last_ci_evidence_id"]])

    def test_an_unexpected_error_pauses_the_contribution(self):
        with mock.patch("pipeline.task_history.build", side_effect=RuntimeError("boom")):
            out = dev.tick(dev.record("waiting_ci"), verdict="failed", evidence=self.evidence())
        self.assertEqual(dev.kinds(out), ["pause_on_processing_error"])
        self.assertEqual(out.report["processing_errors"][0]["step"], "work_history")
        self.assertIsInstance(out.failures[0], isolation.ProcessingError)

    @staticmethod
    def collected(items, **fields):
        return dict({"items": items, "lists": {}, "places": [], "unreadable": [],
                     "failed": {}}, **fields)

    def test_the_conversation_is_recorded_on_every_tick_and_read_once(self):
        collected = self.collected([steer(5, "Please keep the QEMU topology.",
                                          at="2026-11-22T00:00:00Z")])
        with mock.patch("pipeline.conversation.read", return_value=collected) as read:
            out = dev.tick(dev.record("waiting_ci"), verdict="failed", evidence=self.evidence())
        # One read serves the ledger and the history of the same tick.
        read.assert_called_once()
        self.assertEqual(read.call_args.args[2], POLICY["command_authority"]["actor_ids"])
        [ledger] = [e for k, e in out.staged if k == "evidence" and e["kind"] == "conversation"]
        [history] = [e for k, e in out.staged if k == "evidence" and e["kind"] == "work_history"]
        self.assertEqual([i["body"] for i in history["data"]["conversation"]],
                         ["Please keep the QEMU topology."])
        self.assertEqual(history["data"]["conversation"][0]["evidence_id"],
                         ledger["evidence_id"])
        self.assertIn(ledger["evidence_id"], history["data"]["sources"])
        self.assertEqual(out.report["conversation"][0]["evidence_id"], ledger["evidence_id"])
        # The conversation changed no field of the record.
        rec = dev.final(out, None)
        self.assertNotIn("Please keep", json.dumps(rec))
        # A tick that reads nothing new records nothing.
        evidence = dict(self.evidence(), **{e["evidence_id"]: e for k, e in out.staged
                                            if k == "evidence"})
        with mock.patch("pipeline.conversation.read", return_value=collected):
            again = dev.tick(rec, evidence=evidence)
        self.assertFalse([e for k, e in again.staged if k == "evidence"
                          and e["kind"] == "conversation"])

    def test_a_terminal_contribution_is_not_read(self):
        with mock.patch("pipeline.conversation.read") as read:
            dev.tick(dict(dev.record("waiting_ci"), phase="closed", activity="none"),
                     observe=True)
        read.assert_not_called()

    def test_many_items_are_recorded_in_one_record(self):
        many = [steer(i, "z" * 150, at=f"2026-11-{1 + i // 24:02d}T{i % 24:02d}:00:00Z")
                for i in range(1, 450)]
        with mock.patch("pipeline.conversation.read", return_value=self.collected(many)):
            out = dev.tick(dev.record("waiting_ci"), verdict="failed", evidence=self.evidence())
        [ledger] = [e for k, e in out.staged
                    if k == "evidence" and e["kind"] == "conversation"]
        self.assertEqual(len(ledger["data"]["items"]), len(many))
        [history] = [e for k, e in out.staged if k == "evidence" and e["kind"] == "work_history"]
        # Every item is in the history, whole.
        self.assertEqual([item["id"] for item in history["data"]["conversation"]],
                         [item["id"] for item in many])

    def test_a_conversation_list_that_keeps_failing_stops_holding_the_task(self):
        """A list that fails from the tick that allocates the task on: the
        allocation is committed at once, so the grace is measured from its
        durable ``requested_at``; the ticks within the grace build no
        history and charge no dispatch, and the first tick after it builds
        the history without that list, with an alert."""

        calls = []

        def read(api, record, authority, *, now, issue=None, degrade=False):
            calls.append(degrade)
            if not degrade:
                raise collect.CollectError("GET x: HTTP 403", status=403)
            return self.collected([], unreadable=["development_pr/reviews",
                                                  "upstream_pr/comments"],
                                  failed={"development_pr/reviews": 403,
                                          "upstream_pr/comments":
                                              "no HTTP answer: GET y: timed out"})
        rec, evidence = dev.record("waiting_ci"), self.evidence()
        runs = []
        with mock.patch("pipeline.conversation.read", side_effect=read):
            for minutes in (0, 10, 20, 30, 45, 61):
                now = dev.T + timedelta(minutes=minutes)
                # The run of the task is not launched while its history is missing.
                out = dev.tick(rec, verdict="failed", evidence=evidence, now=now,
                               runs=list(runs))
                rec = dev.final(out, rec)
                evidence.update({e["evidence_id"]: e for k, e in out.staged if k == "evidence"})
                runs.insert(0, {"id": 100 + minutes, "status": "completed",
                                "created_at": (now + timedelta(minutes=1)).isoformat()})
                eid = task_history.evidence_id(rec["active_task"]["dedupe_key"])
                if minutes == 0:
                    self.assertEqual(dev.kinds(out), ["record_ci_failure", "request_repair"])
                    requested = rec["active_task"]["requested_at"]
                self.assertEqual(rec["active_task"]["requested_at"], requested)
                self.assertNotIn("skipped_contributions", out.report)
                if minutes < 60:
                    self.assertNotIn(eid, evidence)
                    self.assertIn("deferred", out.report["work_history"][0])
                    if minutes:
                        self.assertEqual(out.report["task_recovery"][0]["decision"],
                                         "waiting for the history and the task file of the task")
        # Each tick reads once for the ledger, and once more for the history
        # when that read failed: the last one without the failing lists.
        self.assertEqual(calls, [False] * 11 + [True])
        history = evidence[eid]
        self.assertEqual(history["data"]["completeness"], {
            "development_pr/reviews": {"unreadable": True, "failed": 403},
            "upstream_pr/comments": {"unreadable": True,
                                     "failed": "no HTTP answer: GET y: timed out"}})
        self.assertEqual(out.report["work_history"][0]["conversation_failed"],
                         {"development_pr/reviews": 403,
                          "upstream_pr/comments": "no HTTP answer: GET y: timed out"})
        [alert] = [a["alert"] for a in out.report["controller"]["alerts"]
                   if "conversation" in a["alert"]]
        self.assertIn("development_pr/reviews (HTTP 403), "
                      "upstream_pr/comments (no HTTP answer: GET y: timed out)", alert)
        self.assertNotIn("HTTP None", alert)
        # The tick that recorded the history and the task file does not
        # launch the run of the task; the next tick, which finds them
        # committed, does.
        self.assertEqual(out.report["task_launches"], [])
        with mock.patch("pipeline.conversation.read", side_effect=read):
            after = dev.tick(rec, verdict="failed", evidence=evidence,
                             now=dev.T + timedelta(minutes=62), runs=list(runs))
        self.assertEqual([item["task_id"] for item in after.report["task_launches"]],
                         [rec["active_task"]["dedupe_key"]])
        self.assertEqual((engine_state(rec), rec["pending_human_action"]),
                         ("development.agent_running", None))

    def test_an_unreadable_conversation_list_does_not_hold_the_task(self):
        collected = self.collected([], unreadable=["development_pr/reviews"])
        with mock.patch("pipeline.conversation.read", return_value=collected):
            out = dev.tick(dev.record("waiting_ci"), verdict="failed", evidence=self.evidence())
        self.assertEqual(dev.kinds(out), ["record_ci_failure", "request_repair"])
        [history] = [e for k, e in out.staged if k == "evidence" and e["kind"] == "work_history"]
        self.assertEqual(history["data"]["completeness"],
                         {"development_pr/reviews": {"unreadable": True}})
        self.assertEqual(out.report["work_history"][0]["conversation_unreadable"],
                         ["development_pr/reviews"])

    def test_an_offline_tick_builds_nothing(self):
        out = dev.tick(dev.running(), observe=False)
        self.assertNotIn("work_history", out.report)
        self.assertFalse([e for k, e in out.staged if k == "evidence"])

    def test_task_in_flight_gets_its_history(self):
        """A task an earlier tick requested whose history this tick records is
        launched by the tick that finds its history and task file committed."""
        record = dev.running(active_task=dict(dev.WORK, tracking_issue=dev.FROZEN_ISSUE))
        runs = [{"id": "1", "name": "other", "status": "completed"}]
        out = dev.tick(record, runs=runs)
        [entry] = out.report["work_history"]
        self.assertEqual(entry["work"], record["active_task"]["dedupe_key"])
        self.assertNotIn("dispatch", entry)
        self.assertEqual(out.report["task_launches"], [])
        staged = {e["evidence_id"]: e for k, e in out.staged if k == "evidence"}
        again = dev.tick(dev.final(out, record), runs=runs, evidence=staged)
        self.assertEqual([item["contribution_id"] for item in again.report["task_launches"]],
                         [dev.running()["contribution_id"]])


class TestPayload(unittest.TestCase):
    """The run of every task is launched with the id of its task file, which
    names its history."""

    def resolve(self, record, root):
        launch = tasks.launch(tasks.request_from_active(record))
        inputs = {"contribution_id": launch["contribution_id"], "task_id": launch["task_id"],
                  "revision": str(launch["revision"]), "task_file": launch["task_file"],
                  "ref": "c" * 40}
        return task_file.resolve(inputs, lambda repository, ref, path:
                                 (Path(root) / path).read_bytes())

    def record(self, description="d"):
        rec = contribution(phase="development", activity="agent_running", revision=4)
        rec["upstream"].update(repository_id=1, base_sha="a" * 40)
        rec["active_task"] = {"dedupe_key": WORK["dedupe_key"], "task": "development_repair",
                              "generation": 0, "revision": 4, "attempt": 1,
                              "requested_at": NOW, "deadline_at": NOW, "launched_at": None,
                              "reason_ids": [], "feedback_evidence_ids": [],
                              "tracking_issue": {"url": "https://x", "description": description}}
        return rec

    def commit(self, root, record):
        """The history and the task file of the task of ``record`` as the
        tick commits them under ``root``: the evidence by id."""
        key = record["active_task"]["dedupe_key"]
        history = task_history.evidence_id(key)
        evidence = {history: {"evidence_id": history, "kind": "work_history"}}
        directory = Path(root) / ".state" / "evidence"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"{history}.json").write_bytes(task_build.file_bytes(evidence[history]))
        task = task_build.build(record, evidence, policy=POLICY, now=NOW,
                               file_digest=task_build.file_digest_reader(Path(root), evidence))
        (directory / f"{task['evidence_id']}.json").write_bytes(task_build.file_bytes(task))
        evidence[task["evidence_id"]] = task
        return evidence

    def test_the_launch_names_the_committed_task_file(self):
        with tempfile.TemporaryDirectory() as root:
            record = self.record("x" * 4000)
            self.commit(root, record)
            task = self.resolve(record, root)
            tid = task_build.evidence_id(WORK["dedupe_key"])
            reference = task["task_file"]
            self.assertEqual(reference["path"], f".state/evidence/{tid}.json")
            self.assertEqual((reference["evidence_id"], reference["ref"],
                              reference["repository"]),
                             (tid, "c" * 40, "riseproject-dev/porting-agent"))
            import hashlib
            self.assertEqual(reference["sha256"], hashlib.sha256(
                (Path(root) / reference["path"]).read_bytes()).hexdigest())
            self.assertEqual(task["context"]["history"]["evidence_id"],
                             task_history.evidence_id(WORK["dedupe_key"]))
            self.assertEqual(task["context"]["tracking_issue"]["description"], "x" * 4000)
            self.assertFalse(task["review_scope_extension"])
            self.assertEqual(task["allowed_operations"], ["append", "rewrite"])

    def test_the_history_reference_of_the_task_file_carries_no_url_or_commit(self):
        with tempfile.TemporaryDirectory() as root:
            record = self.record()
            self.commit(root, record)
            tid = task_build.evidence_id(WORK["dedupe_key"])
            document = json.loads((Path(root) / f".state/evidence/{tid}.json").read_text())
        self.assertEqual(set(document["data"]["context"]["history"]),
                         {"path", "sha256", "evidence_id"})
