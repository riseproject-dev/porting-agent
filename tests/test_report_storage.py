# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The report of every worker is stored, whatever became of its Result.

The rows of ``reconcile.REPORT_VERBS`` (the success rows, and the rows that
record a pushed head that failed a check made after the push) store it as
``worker_report`` evidence bound to the task and name it in their event;
every other fold stores it too, with the reason the Result was not
accepted, and never fails over it. A late Result whose push landed stores it
with the head it pushed (``reconcile.late_report_evidence``)."""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path

import engine
import reconcile
import state
import task_history
import worker_report
from common import canonical_json
from tests import test_development_table as dev
from tests import test_upstream_review_table as up
from tests.helpers import NOW, SHA_A, SHA_B, policy
from tests.test_late_results import publication
from tests.test_worker_report import HISTORY, TOKEN, report

POLICY = policy()


def with_report(rec: dict, outcome: dict, *, task: str | None = None, **report_fields) -> dict:
    """``outcome`` as the Result of the record's task, carrying a history
    and a valid report of that task."""
    work = rec.get("active_task") or {}
    name = task or work.get("task") or "development_repair"
    outcome = copy.deepcopy(outcome)
    outcome["task"] = dict(outcome.get("task") or {}, contribution_id=rec["contribution_id"],
                           revision=rec["revision"], task=name,
                           dedupe_key=work.get("dedupe_key"), generation=work.get("generation", 0),
                           expected_head=SHA_A,
                           context={"history": {"sha256": HISTORY}})
    outcome["worker_report"] = report(contribution_id=rec["contribution_id"],
                                      expected_revision=rec["revision"], task=name,
                                      **report_fields)
    return outcome


def compact(value: dict) -> bytes:
    return json.dumps(value, separators=(",", ":")).encode()


def large(**fields) -> dict:
    """Report fields that make a schema-valid report of just under 32 KiB in
    compact JSON (as a worker's ``json.dump`` writes it), whose indented
    canonical form is larger than 32 KiB."""
    base = report(**fields)
    filler = [{"what": f"step {i} " + "w" * 280, "why": "y" * 400} for i in range(8)]
    approaches = [{"title": f"approach {i}: fix: use foo", "description": "d" * 600,
                   "outcome": "failed" if i % 2 else "adopted", "evidence": "e" * 600,
                   "lesson": "l" * 250} for i in range(10)]
    verification = [{"check": f"check {i}", "result": "passed", "evidence": "v" * 300}
                     for i in range(12)]
    base.update(attempted=filler, approaches=approaches, verification=verification)
    # Pad the summary, then the open items, up to the target size.
    target = worker_report.MAX_REPORT_BYTES - 300
    items = []
    while len(compact(dict(base, open_items=items + ["o" * 300]))) < target and len(items) < 10:
        items.append("o" * 300)
    base["open_items"] = items
    missing = target - len(compact(base))
    base["failures"] = [{"what": "f", "evidence": "x" * min(500, max(0, missing - 30 - 60 * i))}
                        for i in range(max(1, min(8, missing // 500 + 1)))]
    while len(compact(base)) > target:
        base["failures"][-1]["evidence"] = base["failures"][-1]["evidence"][:-50]
    return {k: v for k, v in base.items()
            if k not in ("schema_version", "contribution_id", "expected_revision", "task",
                         "history_digest")}


def fold(rec, outcome):
    """Fold ``outcome``; a pushed Result is read on the branch at its head,
    as the tick reads it."""
    if outcome.get("status") in ("pushed", "published") and "branch_head" not in outcome:
        outcome = dict(outcome, branch_head=outcome.get("head") or outcome.get("candidate"))
    return reconcile.apply_publication(rec, outcome, now=NOW, policy=POLICY, worker_run_id="555")


def stored(staged):
    return [r for kind, r in staged if kind == "evidence" and r["kind"] == "worker_report"]


def events(staged):
    return [r for kind, r in staged if kind == "events"]


class TestDevelopment(unittest.TestCase):
    def test_the_success_rows_store_the_report_of_the_task(self):
        for name, verb in (("published", "record_pushed_patch"),
                           ("no_change", "request_ci_rerun")):
            with self.subTest(result=name):
                rec = dev.running()
                outcome = dev.rerun_outcome(rec) if name == "no_change" else dev.pushed(rec)
                new, staged = fold(rec, with_report(rec, outcome))
                [event] = events(staged)
                [evidence] = stored(staged)
                self.assertEqual(event["kind"], verb)
                self.assertEqual(event["details"]["report_evidence_id"], evidence["evidence_id"])
                self.assertEqual(evidence["data"]["work"], {
                    "dedupe_key": rec["active_task"]["dedupe_key"], "generation": 0,
                    "revision": rec["revision"], "task": "development_repair",
                    "worker_run_id": "555"})
                self.assertEqual(evidence["data"]["verb"], verb)
                self.assertEqual(evidence["evidence_id"],
                                 f"report-example--proj--12-r{rec['revision']}-555")
                # No record field is written for it.
                self.assertNotIn("report", json.dumps(sorted(new)))

    def test_every_other_fold_keeps_the_report_with_the_reason(self):
        for name in ("rejected_validation", "worker_blocked", "rejected_stale", "proposal"):
            with self.subTest(result=name):
                rec = dev.running()
                outcome = with_report(rec, publication(rec, name))
                _new, staged = fold(rec, outcome)
                [evidence] = stored(staged)
                [event] = events(staged)
                self.assertEqual(event["details"]["report_evidence_id"], evidence["evidence_id"])
                self.assertEqual(evidence["data"]["verb"], event["kind"])
                self.assertEqual(evidence["data"]["report"]["summary"],
                                 outcome["worker_report"]["summary"])
                self.assertIsNone(evidence["data"]["head_after"])
                self.assertTrue(evidence["data"]["check"]["reason"])
                if name == "worker_blocked":
                    self.assertEqual(evidence["data"]["rehearsal_evidence_id"],
                                     event["details"]["evidence_id"])
        # A no-change report counted as a rejection (the task carries
        # feedback) is kept too.
        rec = dev.running(active_task=dict(dev.running()["active_task"],
                                           feedback_evidence_ids=["review-1"]),
                          pending_feedback_evidence_ids=["review-1"])
        _new, staged = fold(rec, with_report(rec, publication(rec, "no_change")))
        self.assertEqual([e["kind"] for e in events(staged)], ["reject_patch_proposal"])
        [evidence] = stored(staged)
        self.assertEqual(evidence["data"]["verb"], "reject_patch_proposal")

    def test_a_pushed_patch_rejected_for_its_review_loop_keeps_the_findings(self):
        """The check after the push refused the patch for a P0 finding left
        open: the report is stored, so the repair that follows reads what the
        reviewers found."""
        from tests.test_review_loop import finding, loop

        rec = dev.running()
        open_p0 = loop(finding("P0", "open", 2, None, title="The riscv64 job skips the tests"))
        outcome = dev.pushed(rec, "the review loop of the patch: P0 finding open")
        new, staged = fold(rec, with_report(rec, outcome, review_loop=open_p0))
        [event] = events(staged)
        [evidence] = stored(staged)
        self.assertEqual(event["kind"], "reject_pushed_patch")
        self.assertEqual(event["details"]["report_evidence_id"], evidence["evidence_id"])
        self.assertEqual(evidence["data"]["report"]["review_loop"]["findings"][0]["title"],
                         "The riscv64 job skips the tests")
        self.assertEqual(evidence["data"]["head_after"], SHA_B)
        # A rejection before any push keeps the findings too.
        other = dict(publication(rec, "rejected_validation"), stage="worker_gate")
        _new, staged = fold(rec, with_report(rec, other, review_loop=open_p0))
        [evidence] = stored(staged)
        self.assertEqual(evidence["data"]["report"]["review_loop"]["findings"][0]["title"],
                         "The riscv64 job skips the tests")
        self.assertIsNone(evidence["data"]["head_after"])

    def test_a_late_result_stores_nothing(self):
        rec = dev.running()
        late = with_report(rec, publication(rec, "published"))
        late["task"]["revision"] = rec["revision"] - 1 if rec["revision"] else 99
        out = dev.tick(rec, [late], observe=False)
        self.assertEqual([e["kind"] for k, e in out.staged if k == "events"],
                         ["record_late_effect"])
        self.assertEqual(stored(out.staged), [])

    def test_a_late_result_whose_push_landed_stores_its_report(self):
        """A late Result whose head was read back on the branch is the work
        of a successful worker: CI runs on that head, so the next repair
        must read what was tried there."""
        rec = dev.running()
        late = with_report(rec, publication(rec, "published"), summary="Pinned the QEMU row.")
        late["candidate"] = SHA_B
        late["task"]["revision"] = late["worker_report"]["expected_revision"] = rec["revision"] + 7
        out = dev.tick(rec, [late], observe=False)
        self.assertEqual(dev.kinds(out), ["record_late_effect"])
        [evidence] = stored(out.staged)
        self.assertEqual((evidence["data"]["verb"], evidence["data"]["head_after"]),
                         ("record_late_effect", SHA_B))
        self.assertIn(f"-r{rec['revision'] + 7}-", evidence["evidence_id"])
        event = events(out.staged)[0]
        self.assertEqual(event["details"]["report_evidence_id"], evidence["evidence_id"])
        # The repair after failing CI on that head reads the report.
        from tests.test_task_history import ci_evidence
        ci = dict(ci_evidence("ci-9", SHA_B, at="2026-11-23T10:00:00+00:00"),
                  contribution_id=rec["contribution_id"])
        doc = task_history.document(rec, {"dedupe_key": "k", "task": "development_repair"},
                                    {evidence["evidence_id"]: evidence, "ci-9": ci})
        [report_entry, ci_entry] = doc["timeline"]
        self.assertEqual(report_entry["report"]["summary"], "Pinned the QEMU row.")
        self.assertEqual(ci_entry["after_report"], evidence["evidence_id"])

    def test_a_late_result_that_published_nothing_keeps_its_report(self):
        rec = dev.running()
        for name in ("rejected_validation", "infra_error"):
            with self.subTest(result=name):
                late = with_report(rec, publication(rec, name))
                late["candidate"] = SHA_B
                late["task"]["revision"] = rec["revision"] + 7
                out = dev.tick(rec, [late], observe=False)
                self.assertEqual(dev.kinds(out), ["record_late_effect"])
                [evidence] = stored(out.staged)
                self.assertEqual(evidence["data"]["verb"], "record_late_effect")
                self.assertEqual(evidence["data"]["work"]["revision"], rec["revision"] + 7)
                self.assertIsNone(evidence["data"]["head_after"])
                self.assertNotIn("head_candidate", evidence["data"])


    def test_a_late_result_whose_report_cannot_be_stored_is_recorded_as_such(self):
        rec = dev.running()
        late = with_report(rec, publication(rec, "published"))
        late["candidate"] = SHA_B
        late["task"]["revision"] = rec["revision"] + 7
        late["worker_report"]["expected_revision"] += 1
        out = dev.tick(rec, [late], observe=False)
        self.assertEqual(dev.kinds(out), ["record_late_effect"])
        self.assertEqual(stored(out.staged), [])
        self.assertTrue(events(out.staged)[0]["details"]["report"].startswith("not stored: "))
        self.assertFalse(out.failures)


    def test_a_credential_in_the_report_is_stored_redacted(self):
        rec = dev.running()
        _new, staged = fold(rec, with_report(rec, publication(rec, "published"),
                                             summary=f"pasted {TOKEN}"))
        [evidence] = stored(staged)
        self.assertNotIn(TOKEN, json.dumps(evidence))
        self.assertEqual(state.check_blob(state.record_path("evidence", evidence),
                                          json.dumps(evidence).encode(), POLICY), [])

    def test_an_old_payload_without_a_report_still_folds(self):
        rec = dev.running()
        new, staged = fold(rec, publication(rec, "published"))
        self.assertEqual(engine.state_key(new), "development.waiting_ci")
        self.assertEqual(stored(staged), [])
        self.assertEqual(events(staged)[0]["details"]["report"], "absent")

    def test_an_accepted_result_without_a_storable_report_fails_loudly(self):
        """The gate accepts a Result of a task that carries a history only with
        a valid report, so a success fold never drops it: the fold raises,
        and the tick pauses the contribution instead of folding the Result
        without its report."""
        def invalid(outcome):
            outcome["worker_report"]["expected_revision"] += 1
        def missing(outcome):
            del outcome["worker_report"]
        def unreadable(outcome):
            del outcome["worker_report"]
            outcome["worker_report_error"] = "report.json cannot be read: not a regular file"
        for name, spoil in (("invalid", invalid), ("missing", missing),
                            ("unreadable", unreadable)):
            with self.subTest(report=name):
                rec = dev.running()
                outcome = with_report(rec, publication(rec, "published"))
                spoil(outcome)
                with self.assertRaisesRegex(worker_report.ReportError,
                                            "record_pushed_patch Result"):
                    fold(rec, outcome)
                out = dev.tick(rec, [outcome], observe=False, head=SHA_B)
                self.assertEqual(dev.kinds(out), ["pause_on_processing_error"])
                self.assertEqual(stored(out.staged), [])
                paused = dev.final(out, rec)
                self.assertIn("carries no report that can be stored",
                              paused["paused_reason"])
                self.assertIn(rec["active_task"]["dedupe_key"], paused["paused_reason"])
                # The Result is never folded without its report.
                self.assertEqual(engine.state_key(paused), "development.fix_needed")
                self.assertTrue(paused["paused"])


class TestUpstreamReview(unittest.TestCase):
    def running(self):
        return up.record("agent_running", active_task=dict(up.REVISION_TASK))

    def test_a_published_revision_and_a_no_change_answer_store_the_report(self):
        for name, verb in (("published", "record_pushed_revision"),
                           ("no_change", "require_reviewer_answer")):
            with self.subTest(result=name):
                rec = self.running()
                result = (up.published(rec, SHA_B) if name == "published"
                          else publication(rec, name))
                _new, staged = fold(rec, with_report(rec, result))
                [evidence] = stored(staged)
                self.assertEqual(events(staged)[0]["kind"], verb)
                self.assertEqual(evidence["data"]["head_after"],
                                 SHA_B if name == "published" else None)

    def test_a_rejected_revision_keeps_the_report(self):
        rec = self.running()
        _new, staged = fold(rec, with_report(rec, publication(rec, "rejected_validation")))
        self.assertEqual(events(staged)[0]["kind"], "reject_patch_proposal")
        [evidence] = stored(staged)
        self.assertEqual(evidence["data"]["check"]["stage"], "validation")


class TestSubmission(unittest.TestCase):
    def test_an_accepted_rewrite_stores_its_report(self):
        from tests import test_handoff as th
        world = th.submitted()
        outcome = with_report(world.record, world.rewrite_outcome(), task="submission_rewrite")
        out = world.tick(th.at(1), publications=[outcome])
        [evidence] = stored(out.staged)
        accept = next(e for k, e in out.staged if k == "events"
                      and e["kind"] == "accept_submission_rewrite")
        self.assertEqual(accept["details"]["report_evidence_id"], evidence["evidence_id"])

    def test_a_failed_or_unusable_rewrite_keeps_its_report(self):
        from tests import test_handoff as th
        world = th.submitted()
        outcome = with_report(world.record, world.rewrite_outcome("fail", ["no changelog"]),
                              task="submission_rewrite")
        out = world.tick(th.at(1), publications=[outcome])
        self.assertIn("reject_submission_rewrite", world.kinds(out))
        [evidence] = stored(out.staged)
        self.assertEqual(evidence["data"]["verb"], "reject_submission_rewrite")
        self.assertIn("no changelog", evidence["data"]["check"]["reason"])
        self.assertTrue(evidence["data"]["submission_evidence_id"])
        world = th.submitted()
        outcome = with_report(world.record, world.rewrite_outcome(verdict="maybe"),
                              task="submission_rewrite")
        out = world.tick(th.at(1), publications=[outcome])
        self.assertIn("allocate_task_retry", world.kinds(out))
        [evidence] = stored(out.staged)
        self.assertEqual(evidence["data"]["verb"], "allocate_task_retry")


class TestLargeReport(unittest.TestCase):
    """A compact report just under the cap that the gate accepts is stored
    by every success fold, although its indented canonical form is larger
    than the cap."""

    def check_accepted(self, outcome: dict) -> None:
        value = outcome["worker_report"]
        data = compact(value)
        self.assertLess(len(data), worker_report.MAX_REPORT_BYTES)
        self.assertGreater(len(canonical_json(value).encode()), worker_report.MAX_REPORT_BYTES)
        # The check the worker gate and the submission checks run on the file.
        self.assertEqual(worker_report.check(outcome["task"], data), value)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "report.json"
            path.write_bytes(data)
            self.assertEqual(worker_report.check_path(outcome["task"], path), value)

    def test_every_development_and_revision_success_fold_stores_it(self):
        cases = [(dev.running, lambda rec, name: (dev.rerun_outcome(rec) if name == "no_change"
                                                  else publication(rec, name)), name, verb)
                 for name, verb in (("published", "record_pushed_patch"),
                                    ("no_change", "request_ci_rerun"))]
        def revision():
            return up.record("agent_running", active_task=dict(up.REVISION_TASK))
        cases += [(revision, lambda rec, name: (up.published(rec, SHA_B) if name == "published"
                                                else publication(rec, name)), name, verb)
                  for name, verb in (("published", "record_pushed_revision"),
                                     ("no_change", "require_reviewer_answer"))]
        for make, result, name, verb in cases:
            with self.subTest(result=name, verb=verb):
                rec = make()
                outcome = with_report(rec, result(rec, name), **large())
                self.check_accepted(outcome)
                _new, staged = fold(rec, outcome)
                [evidence] = stored(staged)
                self.assertEqual(events(staged)[0]["kind"], verb)
                self.assertEqual(events(staged)[0]["details"]["report_evidence_id"],
                                 evidence["evidence_id"])
                self.assertEqual(len(evidence["data"]["report"]["approaches"]), 10)

    def test_the_submission_success_folds_store_it(self):
        from tests import test_handoff as th
        world = th.submitted()
        outcome = with_report(world.record, world.rewrite_outcome(), task="submission_rewrite",
                              **large())
        self.check_accepted(outcome)
        out = world.tick(th.at(1), publications=[outcome])
        self.assertEqual([e["data"]["verb"] for e in stored(out.staged)],
                         ["accept_submission_rewrite"])

    def test_a_dict_over_the_cap_in_compact_json_is_still_refused(self):
        rec = dev.running()
        outcome = with_report(rec, publication(rec, "published"), **large())
        outcome["worker_report"]["summary"] = "s" * 1000
        outcome["worker_report"]["open_items"] = ["o" * 300] * 10
        self.assertGreater(len(compact(outcome["worker_report"])),
                           worker_report.MAX_REPORT_BYTES)
        with self.assertRaises(worker_report.ReportError):
            worker_report.check(outcome["task"], outcome["worker_report"])

    def test_a_rejected_push_never_fails_over_its_report(self):
        """Nothing checked the report before the push, so the row that
        records a pushed head a check rejected is taken whatever the report
        is, and its evidence says why the head was rejected."""
        def valid(outcome):
            pass
        def invalid(outcome):
            outcome["worker_report"]["expected_revision"] += 1
        def missing(outcome):
            del outcome["worker_report"]
        def unreadable(outcome):
            del outcome["worker_report"]
            outcome["worker_report_error"] = "report.json cannot be read: not a regular file"
        for name, spoil in (("valid", valid), ("invalid", invalid), ("missing", missing),
                            ("unreadable", unreadable)):
            with self.subTest(report=name):
                rec = dev.running()
                outcome = with_report(rec, dev.pushed(rec, "the worker report is missing"))
                spoil(outcome)
                new, staged = fold(rec, outcome)
                [event] = events(staged)
                self.assertEqual(event["kind"], "reject_pushed_patch")
                self.assertEqual((engine.state_key(new), new["fork"]["head_sha"], new["paused"]),
                                 ("development.fix_needed", SHA_B, False))
                [evidence] = stored(staged)
                self.assertEqual(event["details"]["report_evidence_id"], evidence["evidence_id"])
                self.assertEqual(evidence["data"]["check"],
                                 {"stage": "review_loop", "reason": "the worker report is missing"})
                self.assertEqual(evidence["data"]["head_after"], SHA_B)
                self.assertEqual("No report of this task was stored" in evidence["summary"],
                                 name != "valid")
                # The history of the next task carries the reason.
                import task_history
                entry = task_history._report_entry(evidence)
                self.assertEqual(entry["check"]["reason"], "the worker report is missing")
                self.assertEqual(task_history._short(dict(entry, seq=1))["check"]["stage"],
                                 "review_loop")
                out = dev.tick(rec, [outcome], observe=False, head=SHA_B)
                self.assertEqual((dev.kinds(out)[0], out.failures), ("reject_pushed_patch", []))


class TestFoldFromArtifact(unittest.TestCase):
    """End to end: the publication artifact as the controller unpacks it,
    read by ``reconcile._publication_outcomes`` and folded by the tick. The
    fold checks the bytes of the file, exactly as the gate did."""

    def tick_with(self, files: dict[str, bytes | None], *, link: bool = False):
        rec = dev.running()
        outcome = with_report(rec, publication(rec, "published"))
        body = outcome.pop("worker_report")
        task = outcome.pop("task")
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root) / "555"
            directory.mkdir()
            (directory / "outcome.json").write_text(json.dumps(outcome))
            (directory / "task.json").write_text(json.dumps(task))
            (directory / "artifact-id").write_text("999")
            data = files.get("report.json", compact(body))
            if link:
                (directory / "real.json").write_bytes(data)
                (directory / "report.json").symlink_to(directory / "real.json")
            elif data is not None:
                (directory / "report.json").write_bytes(data)
            gate = worker_report.check_path(task, directory / "report.json") \
                if data is not None and not link else None
            [loaded] = reconcile._publication_outcomes(root)
        return rec, gate, dev.tick(rec, [loaded], observe=False, head=SHA_B)

    def test_a_report_the_gate_accepted_is_stored(self):
        rec = dev.running()
        base = with_report(rec, publication(rec, "published"))["worker_report"]
        big = with_report(rec, publication(rec, "published"), **large())["worker_report"]
        cases = {
            "compact": compact(base),
            "indented": json.dumps(base, indent=4).encode(),
            # Escapes and number forms that grow when the parsed document is
            # serialized again, and a lone surrogate that cannot be encoded.
            "escapes": compact(dict(base, summary="caf\u00e9 \ud800 done")).replace(
                b'"schema_version":1', b'"schema_version":1e0'),
            "just under the cap": compact(big),
        }
        self.assertIn(b'"schema_version":1e0', cases["escapes"])
        self.assertIn(b"\\ud800", cases["escapes"])
        for name, data in cases.items():
            with self.subTest(report=name):
                self.assertLessEqual(len(data), worker_report.MAX_REPORT_BYTES)
                _rec, gate, out = self.tick_with({"report.json": data})
                self.assertIsNotNone(gate)
                self.assertEqual(dev.kinds(out)[0], "record_pushed_patch")
                [evidence] = stored(out.staged)
                self.assertEqual(dev.kinds(out).count("pause_on_processing_error"), 0)
                event = next(e for k, e in out.staged if k == "events")
                self.assertEqual(event["details"]["report_evidence_id"], evidence["evidence_id"])
                # The staged record can be written by the store.
                blob = canonical_json(evidence).encode()
                self.assertEqual(state.check_blob(state.record_path("evidence", evidence),
                                                  blob, POLICY), [])

    def test_a_missing_or_linked_report_pauses_the_contribution(self):
        for name, files, link in (("missing", {"report.json": None}, False),
                                  ("link", {}, True)):
            with self.subTest(report=name):
                rec, _gate, out = self.tick_with(files, link=link)
                self.assertEqual(dev.kinds(out), ["pause_on_processing_error"])
                self.assertEqual(stored(out.staged), [])
                reason = dev.final(out, rec)["paused_reason"]
                self.assertIn("carries no report that can be stored", reason)
                if link:
                    self.assertIn("not a regular file", reason)


if __name__ == "__main__":
    unittest.main()
