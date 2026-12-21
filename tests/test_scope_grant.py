# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The scope grant of a resume: the exact paths and the history operations
a command of the command authority adds to the write tasks that follow it,
and nothing else adds."""

from __future__ import annotations

import unittest

from pipeline import commands, engine, schemas, tasks
from tests.helpers import NOW, apply_command, contribution

GRANT = ('/upstreaming resume revision=8 paths=pyproject.toml,.github/workflows/CI.yml '
         'operations=rewrite reason="regenerate CI.yml from pyproject.toml"')


def waiting(kind="answer_question", phase="upstream_review", **over):
    over.setdefault("scope_paths", [".github/workflows/CI.yml"])
    rec = contribution(phase=phase, activity="waiting_human", revision=8,
                       pending_human_action={"kind": kind, "requested_at": NOW,
                                             "reminded_at": None, "escalated_at": None,
                                             "counter": None}, **over)
    if phase == "upstream_review":
        rec["upstream_pr"] = {"number": 5, "id": 9, "url": "https://github.com/example/proj/pull/5",
                              "head_ref": "riscv64", "base_ref": "main", "head_sha": rec["fork"]["head_sha"],
                              "head_repository_id": 2, "registered_by": {"id": 1, "login": "owner"}}
    return rec


def apply(rec, body, **kw):
    return apply_command(rec, commands.parse(body), command_id="comment-7", **kw)


def task_payload(rec, task="upstream_revision"):
    rec = dict(rec, active_task={"dedupe_key": f"k:{task}", "task": task, "generation": 0,
                                 "revision": rec["revision"], "requested_at": NOW,
                                 "reason_ids": [], "feedback_evidence_ids": []})
    request = tasks.request_from_active(rec)
    paths, context = tasks.payload_inputs(request, rec, {}, plan_reference=lambda _e: {})
    return tasks.task_data(request, rec, allowed_paths=paths, context=context)


class TestResumeGrantsTheScope(unittest.TestCase):
    def test_the_answer_of_a_question_grants_paths_and_rewrite(self):
        out = apply(waiting(), GRANT)
        self.assertTrue(out.accepted, out.reason)
        self.assertEqual(out.verb, "resume_upstream_revision")
        self.assertEqual(engine.state_key(out.record), "upstream_review.fix_needed")
        grant = out.record["scope_grant"]
        self.assertEqual(grant["paths"], ["pyproject.toml", ".github/workflows/CI.yml"])
        self.assertEqual(grant["operations"], ["rewrite"])
        self.assertEqual(grant["command_id"], "comment-7")
        self.assertEqual(grant["revision"], 8)
        self.assertEqual(out.event["details"]["scope_grant"], grant)
        schemas.validate("contribution", out.record)
        # The admitted scope is not changed by the grant itself: a pushed
        # patch adds the files it changed, as for every accepted push.
        self.assertEqual(out.record["scope_paths"], [".github/workflows/CI.yml"])

    def test_the_next_revision_task_carries_the_grant(self):
        rec = apply(waiting(), GRANT).record
        payload = task_payload(rec)
        self.assertEqual(payload["allowed_paths"], [".github/workflows/CI.yml", "pyproject.toml"])
        self.assertEqual(payload["allowed_operations"], ["append", "rewrite"])
        self.assertFalse(payload["review_scope_extension"])
        self.assertIn("may change `pyproject.toml`, `.github/workflows/CI.yml` and may deliver "
                      "a `rewrite`", payload["instructions"])
        history = {"evidence_id": "h", "path": ".state/evidence/h.json", "sha256": "0" * 64}
        schemas.validate("task", dict(payload, context=dict(payload["context"], history=history)))

    def test_without_a_grant_a_revision_only_appends_within_scope(self):
        payload = task_payload(waiting())
        self.assertEqual(payload["allowed_paths"], [".github/workflows/CI.yml"])
        self.assertEqual(payload["allowed_operations"], ["append"])
        self.assertNotIn("granted", payload["instructions"])

    def test_a_grant_applies_to_write_tasks_only(self):
        rec = apply(waiting(), GRANT).record
        self.assertEqual(tasks.allowed_operations("planning", rec), [])
        self.assertEqual(tasks.allowed_operations(tasks.SUBMISSION_REWRITE, rec), [])
        self.assertEqual(tasks.granted_paths("planning", rec, ["a"]), ["a"])

    def test_a_development_resume_grants_paths(self):
        rec = waiting(phase="development", scope_paths=["a"])
        out = apply(rec, "/upstreaming resume revision=8 paths=b/c.toml")
        self.assertTrue(out.accepted, out.reason)
        self.assertEqual(out.verb, "resume_development")
        payload = task_payload(out.record, "development_repair")
        self.assertEqual(payload["allowed_paths"], ["a", "b/c.toml"])
        self.assertEqual(payload["allowed_operations"], ["append", "rewrite"])

    def test_a_path_the_scope_matches_is_not_added_again(self):
        rec = apply(waiting(scope_paths=[".github/workflows/*"]), GRANT).record
        self.assertEqual(task_payload(rec)["allowed_paths"], [".github/workflows/*", "pyproject.toml"])

    def test_a_plain_resume_keeps_the_grant_and_append_withdraws_rewrite(self):
        granted = apply(waiting(), GRANT).record
        again = dict(granted, activity="waiting_human",
                     pending_human_action=waiting()["pending_human_action"])
        kept = apply(again, "/upstreaming resume revision=9")
        self.assertTrue(kept.accepted, kept.reason)
        self.assertEqual(kept.record["scope_grant"], granted["scope_grant"])
        withdrawn = apply(again, "/upstreaming resume revision=9 operations=append")
        self.assertEqual(withdrawn.record["scope_grant"]["operations"], ["append"])
        self.assertEqual(withdrawn.record["scope_grant"]["paths"], [])
        self.assertEqual(task_payload(withdrawn.record)["allowed_operations"], ["append"])

    def test_a_new_generation_clears_the_grant(self):
        rec = apply(waiting(), GRANT).record
        self.assertIsNone(engine.reset_generation(rec)["scope_grant"])

    def test_a_glob_or_an_unsafe_path_is_refused(self):
        for paths in ("src/*", "a,b?", "../x", ".git/config", "/etc/passwd"):
            with self.subTest(paths=paths):
                rec = waiting()
                out = apply(rec, f'/upstreaming resume revision=8 paths="{paths}"')
                self.assertFalse(out.accepted)
                self.assertEqual(out.record, rec)
        out = apply(waiting(), '/upstreaming resume revision=8 paths="src/*"')
        self.assertIn("exact paths", out.reason)

    def test_a_grant_beyond_the_scope_bound_is_refused(self):
        many = ",".join(f"f{i}" for i in range(64))
        out = apply(waiting(), f"/upstreaming resume revision=8 paths={many}")
        self.assertFalse(out.accepted)

    def test_a_resume_that_requests_no_write_task_refuses_a_grant(self):
        # `answer_reviewer` resumes to the wait for review: no task follows.
        rec = waiting(kind="answer_reviewer")
        out = apply(rec, GRANT)
        self.assertFalse(out.accepted)
        self.assertIn("resume_upstream_review", out.reason)
        self.assertEqual(out.record, rec)
        # A resume that ends a pause only ends the pause.
        paused = waiting(paused=True, paused_at=NOW, paused_by="human")
        self.assertFalse(apply(paused, GRANT).accepted)

    def test_a_stale_revision_grants_nothing(self):
        rec = waiting()
        out = apply(rec, GRANT.replace("revision=8", "revision=7"))
        self.assertFalse(out.accepted)
        self.assertEqual(out.record, rec)


class TestTheGrantIsShown(unittest.TestCase):
    def test_the_status_of_the_resume_names_the_grant(self):
        from pipeline import status_ledger
        out = apply(waiting(), GRANT)
        event = dict(out.event, sequence=9)
        body = status_ledger.render(event, out.record, "https://github.com/run")
        self.assertIn("Scope grant: paths `pyproject.toml, .github/workflows/CI.yml`, "
                      "operations `rewrite`.", body)


    def test_a_question_offers_the_grant_and_its_command_parses(self):
        from pipeline import status_ledger
        for phase, verb in (("upstream_review", "resume_upstream_revision"),
                            ("development", "resume_development")):
            rec = waiting(phase=phase)
            key = "answer_question" if phase == "upstream_review" else f"{phase}.answer_question"
            text = status_ledger._fill(status_ledger.PENDING_ENTRIES[key][1], rec)
            [grant] = [line.strip() for line in text.splitlines() if "paths=FILE,FILE" in line]
            with self.subTest(phase=phase):
                self.assertEqual("operations=rewrite" in grant, phase == "upstream_review")
                out = apply(rec, grant.replace("FILE,FILE", "pyproject.toml"))
                self.assertTrue(out.accepted, out.reason)
                self.assertEqual(out.verb, verb)


if __name__ == "__main__":
    unittest.main()
