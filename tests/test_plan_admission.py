# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The verified plan decides through the table's rows of
``planning.agent_running``: ``admit_development``,
``park_planning``, ``close_planning``, or
``reject_plan`` (``exhaust_failed_tasks`` once the attempts are
spent). The matrix covers every decision, with and without a recorded
``admission_override``, with and without a recorded refresh."""

from __future__ import annotations

import copy
import fnmatch
import itertools
import unittest
from datetime import datetime

from pipeline import (
    collect,
    commands,
    engine,
    lifecycle,
    schemas,
    status_ledger,
    tasks,
)
from pipeline import (
    tick as tick_module,
)
from tests import helpers
from tests.helpers import NOW, SHA_A, SHA_C, apply_command, contribution, plan, policy, task_node

POLICY = policy(read_only=False)
OVERRIDE = {"class": "optimized_backend", "paths": ["src/*", "setup.py"], "reason": "reviewed"}
# Refreshes: none (the fork the controller created before planning, with its
# development branch at the base), one that began with the fork and
# development PR the record still holds, and one whose development PR no
# longer matches. Every plan is admitted on the fork the record names.
FORK = {"repository_id": 2, "name": "riseproject-upstreaming/proj", "head_ref": "riscv64-dev",         "head_sha": SHA_A, "pr_number": 1}
FRESH_FORK = dict(FORK, head_sha=SHA_C, pr_number=None)
REFRESHES = {
    "none": (None, FRESH_FORK),
    "matching": ({"command_id": "c", "reason": "r", "from_phase": "development",
                  "head_sha": SHA_A, "pr_number": 1}, FORK),
    "stale": ({"command_id": "c", "reason": "r", "from_phase": "development",
               "head_sha": SHA_A, "pr_number": 7}, FORK),
}
# The verified source identity and base the controller binds each generation.
SOURCE = {"repository_id": 1, "base_ref": "main", "base_sha": SHA_C}
RATIONALE = "The plan explains its decision from the sources it read."


def planning(*, override=None, refresh="none", attempts=0):
    """A record whose planning task runs, as the table leaves it."""
    refresh_value, fork = REFRESHES[refresh]
    record = contribution(phase="planning", activity="agent_running", revision=4,
                          fork=copy.deepcopy(fork), admission_class=None,
                          refresh=copy.deepcopy(refresh_value),
                          admission_override=copy.deepcopy(override))
    record["active_task"] = {"dedupe_key": "example--proj/12@0.r4:planning",
                             "task": "planning", "generation": 0, "revision": 4,
                             "attempt": 1, "requested_at": NOW,
                             "deadline_at": "2026-11-24T09:00:00+00:00",
                             "launched_at": None, "reason_ids": [], "feedback_evidence_ids": []}
    record["budget"]["failed_tasks"] = attempts
    schemas.validate("contribution", record)
    return record


def result(record, research):
    out = {"status": "planning", "worker_run_id": "77", "publication_artifact_id": 5,
           "task": {"contribution_id": record["contribution_id"], "revision": record["revision"],
                    "generation": 0, "dedupe_key": record["active_task"]["dedupe_key"],
                    "task": "planning"},
           "proposal": {"diagnosis": "complete research"},
           "artifact": {"digest": "sha256:" + "0" * 64}}
    if research is not None:
        out["plan"] = research
    return out


def pypi_document(version, *files, source="https://github.com/example/proj"):
    """A PyPI JSON document whose latest release is ``version`` with ``files``
    (a name, or a ``(name, yanked)`` pair), whose metadata names the
    repository ``source``."""
    urls = [{"filename": f, "yanked": False} if isinstance(f, str)
            else {"filename": f[0], "yanked": f[1]} for f in files]
    return {"info": {"version": version, "project_urls": {"Source": source}}, "urls": urls}


RISCV_WHEEL = "proj-2.4.1-cp312-cp312-manylinux_2_39_riscv64.whl"
RISCV = pypi_document("2.4.1", "proj-2.4.1.tar.gz", RISCV_WHEEL,
                      "proj-2.4.1-cp312-cp312-manylinux_2_17_x86_64.whl")
PURE = pypi_document("2.4.1", "proj-2.4.1-py3-none-any.whl", "proj-2.4.1.tar.gz")
X86_ONLY = pypi_document("2.4.1", "proj-2.4.1-cp312-cp312-manylinux_2_17_x86_64.whl")


class Reader:
    """A PyPI reader that serves fixed documents and counts its calls; no
    test reaches the network."""

    def __init__(self, documents=None, error=None):
        self.documents = documents if documents is not None else {"proj": RISCV}
        self.error = error
        self.calls = []

    def __call__(self, name):
        self.calls.append(name)
        if self.error:
            raise self.error
        return self.documents.get(name)


def fold(record, research, pypi=None):
    return tick_module.apply_publication(record, result(record, research), now=NOW,
                                       policy=POLICY, worker_run_id="77",
                                       pypi=pypi or Reader())


def reject_then_wait(case, record, research, pypi=None):
    """The rejection that spends `failed_tasks` is `reject_plan` like every
    other, back to `planning.idle`; the next tick takes
    `exhaust_failed_tasks` from there. Returns the record that waits."""
    limit = lifecycle.budget_limit("failed_tasks", POLICY)
    case.assertEqual(record["budget"]["failed_tasks"], limit - 1)
    rejected, staged = fold(record, research, pypi=pypi)
    case.assertEqual(verb_of(staged), "reject_plan")
    case.assertEqual((engine.state_key(rejected), rejected["budget"]["failed_tasks"]),
                     ("planning.idle", limit))
    snapshot = tick_module.Snapshot({"c": copy.deepcopy(rejected)}, {}, {})
    out = tick_module.tick(None, snapshot, policy=POLICY,
                         now=datetime.fromisoformat("2026-11-23T10:00:00+00:00"),
                         publications=[],
                         observe=False, task_runs=[])
    case.assertEqual([r["kind"] for kind, r in out.staged if kind == "events"],
                     ["exhaust_failed_tasks"])
    [waiting] = [r for kind, r in out.staged if kind == "contributions"]
    case.assertEqual(engine.state_key(waiting), "planning.waiting_human")
    case.assertEqual((waiting["pending_human_action"]["kind"],
                      waiting["pending_human_action"]["counter"]),
                     ("planning_failed", "failed_tasks"))
    return rejected, waiting


def verb_of(staged):
    kinds = [r["kind"] for kind, r in staged if kind == "events"]
    assert len(kinds) == 1, kinds
    return kinds[0]


# The research of every decision, and what an invalid plan looks like.
DECISIONS = {
    "develop": plan("develop", rationale=RATIONALE),
    "develop_incomplete_scope": plan("develop", covered=("a", "docs/index.md"),
                                        rationale=RATIONALE),
    "park": plan("park", rationale=RATIONALE),
    "close": plan("close", rationale=RATIONALE),
    "unknown_decision": plan("maybe", rationale=RATIONALE),
    "no_plan": None,
}
OVERRIDES = {"none": None, "full": OVERRIDE,
             "class_only": {"class": "optimized_backend", "reason": "r"}}


def expected(decision, override, refresh):
    """The verb the table takes, by the decision and the override; a refresh
    changes none of it."""
    if decision in ("unknown_decision", "no_plan"):
        return "reject_plan"
    if decision == "close":
        return "close_planning"
    if decision == "park" and override == "none":
        return "park_planning"
    if decision == "park" and override == "class_only":
        return "reject_plan"  # no scope paths: the admitted scope is incomplete
    if decision == "develop_incomplete_scope":
        return "reject_plan"  # the admission checks the scope
    return "admit_development"


TARGETS = {"admit_development": "development.fix_needed",
           "park_planning": "parked.idle",
           "close_planning": "closed.idle",
           "reject_plan": "planning.idle",
           "exhaust_failed_tasks": "planning.waiting_human"}


class TestPlanDecisionMatrix(unittest.TestCase):
    def test_every_decision_with_and_without_override_and_refresh(self):
        count = 0
        for (decision, research), (override_name, override), refresh in itertools.product(
                DECISIONS.items(), OVERRIDES.items(), REFRESHES):
            record = planning(override=override, refresh=refresh)
            verb = expected(decision, override_name, refresh)
            with self.subTest(decision=decision, override=override_name, refresh=refresh):
                new, staged = fold(record, copy.deepcopy(research))
                schemas.validate("contribution", new)
                event = [r for kind, r in staged if kind == "events"][0]
                self.assertEqual(verb_of(staged), verb)
                self.assertEqual(engine.state_key(new), TARGETS[verb])
                self.assertEqual(event["details"]["verb"], verb)
                self.assertIsNone(new["active_task"])
                evidence = [r for kind, r in staged if kind == "evidence"]
                # The plan, when there is one, and why a rejected plan was
                # rejected, for the planner of the next attempt.
                self.assertEqual([e["kind"] for e in evidence if e["kind"] == "plan"],
                                 [] if research is None else ["plan"])
                attempts = [e for e in evidence if e["kind"] == "worker_report"]
                rejected = verb in ("reject_plan", "exhaust_failed_tasks")
                self.assertEqual(len(attempts), 1 if rejected else 0)
                for attempt in attempts:
                    self.assertEqual(attempt["data"]["check"]["reason"],
                                     event["details"]["why"])
                    self.assertEqual(attempt["data"].get("plan_evidence_id"),
                                     event["details"].get("evidence_id"))
                self.assertEqual(len(evidence), len(attempts) + (research is not None))
                self.check(verb, record, new, event, research, override_name, override)
                count += 1
        self.assertEqual(count, len(DECISIONS) * len(OVERRIDES) * len(REFRESHES))

    def check(self, verb, record, new, event, research, override_name, override):
        decision = (research or {}).get("proposal") or {}
        if verb == "admit_development":
            self.assertEqual(new["revision"], record["revision"] + 1)
            self.assertIsNone(new["admission_override"])
            self.assertIsNone(new["refresh"])
            self.assertEqual(new["plan_evidence_id"], event["details"]["evidence_id"])
            if decision["decision"] == "park":
                # The override applies against a decision park.
                self.assertEqual((new["admission_class"], new["scope_paths"]),
                                 (override["class"], override["paths"]))
                self.assertEqual(event["details"]["admission_override"], override)
            else:
                self.assertEqual((new["admission_class"], new["scope_paths"]),
                                 (decision["admission_class"], decision["allowed_paths"]))
                if override:
                    self.assertEqual(event["details"]["admission_override_cleared"], override)
            # The coverage of the plan is recorded for the admitted scope; an
            # override's paths are the human's scope and are not refused for it.
            covered = [p for area in decision["path_coverage"] for p in area["paths"]]
            complete = all(any(fnmatch.fnmatchcase(p, g) for g in new["scope_paths"])
                           for p in covered)
            self.assertEqual(new["scope_coverage_complete"], complete)
            # The fork, its head and its development PR are those recorded.
            self.assertEqual(new["fork"], record["fork"])
        elif verb == "park_planning":
            self.assertEqual(new["revision"], record["revision"])
            self.assertEqual((new["parked_reason"], new["previous_phase"]),
                             (RATIONALE, "planning"))
            # A recorded refresh and the fork it began with are kept, inert in
            # `parked.idle` until `restart_generation` resets the generation.
            self.assertEqual((new["refresh"], new["fork"]), (record["refresh"], record["fork"]))
        elif verb == "close_planning":
            # The reason is derived from PyPI: the reader serves a riscv64 wheel.
            self.assertEqual((new["terminal_reason"], new["revision"]),
                             ("already_released", record["revision"]))
            self.assertEqual(event["details"]["rationale"], RATIONALE)
            self.assertEqual(event["details"]["pypi"],
                             {"proj": {"version": "2.4.1", "served_by": "riscv64",
                                       "wheel": RISCV_WHEEL}})
            if override:
                # The override is not applied against a decision close.
                self.assertEqual(event["details"]["admission_override_not_applied"], override)
            else:
                self.assertNotIn("admission_override_not_applied", event["details"])
        else:
            self.assertEqual(new["revision"], record["revision"] + 1)
            self.assertEqual(new["budget"]["failed_tasks"], 1)
            # A rejected plan changes neither the override nor the refresh.
            self.assertEqual((new["admission_override"], new["refresh"]),
                             (record["admission_override"], record["refresh"]))

    def test_spent_failed_tasks_wait_for_a_human_on_the_next_tick(self):
        limit = lifecycle.budget_limit("failed_tasks", POLICY)
        for decision in ("unknown_decision", "no_plan", "develop_incomplete_scope"):
            with self.subTest(decision=decision):
                record = planning(attempts=limit - 1)
                _rejected, new = reject_then_wait(self, record,
                                                  copy.deepcopy(DECISIONS[decision]))
                resumed = apply_command(new, commands.parse(
                    f'/upstreaming resume revision={new["revision"]} reason="looked"'))
                self.assertEqual((resumed.verb, engine.state_key(resumed.record),
                                  resumed.record["budget"]["failed_tasks"]),
                                 ("resume_planning", "planning.idle", 0))

    def test_an_admitted_plan_drops_the_series_requirements_of_the_plan_it_replaces(self):
        """Series requirements are measured against a plan: the evidence
        pending when a refreshed plan is admitted was measured against the
        plan it replaces, so it is dropped and named in the event, and the
        next task carries none of it. Every other pending feedback is
        kept."""
        record = planning(refresh="matching")
        record["pending_feedback_evidence_ids"] = ["review-1", "series-requirements-2-aaaa"]
        committed = {"review-1": {"evidence_id": "review-1", "kind": "human_relay"},
                     "series-requirements-2-aaaa": {"evidence_id": "series-requirements-2-aaaa",
                                                    "kind": "series_requirements"}}
        new, staged = tick_module.apply_publication(
            record, result(record, copy.deepcopy(DECISIONS["develop"])), now=NOW, policy=POLICY,
            worker_run_id="77", pypi=Reader(), evidence=committed)
        self.assertEqual(verb_of(staged), "admit_development")
        self.assertEqual(new["pending_feedback_evidence_ids"], ["review-1"])
        event = next(r for kind, r in staged if kind == "events")
        self.assertEqual(event["details"]["superseded_series_requirements"],
                         ["series-requirements-2-aaaa"])
        # With nothing superseded the pending feedback is kept and unnamed.
        record["pending_feedback_evidence_ids"] = ["review-1"]
        new, staged = tick_module.apply_publication(
            record, result(record, copy.deepcopy(DECISIONS["develop"])), now=NOW, policy=POLICY,
            worker_run_id="77", pypi=Reader(), evidence=committed)
        self.assertEqual(new["pending_feedback_evidence_ids"], ["review-1"])
        event = next(r for kind, r in staged if kind == "events")
        self.assertNotIn("superseded_series_requirements", event["details"])

    def test_a_refreshed_plan_with_an_incomplete_scope_is_rejected(self):
        """`admit_development` has its scope guard for a refreshed plan too:
        a refreshed develop plan whose scope is incomplete takes
        `reject_plan` and keeps the refresh and the fork, so no repair task
        is requested with a scope the worker could widen; the next complete
        plan returns to the fork, and a spent `failed_tasks` waits for a
        human on the next tick."""
        incomplete = {
            "coverage the scope omits": plan("develop", covered=("a", "docs/index.md"),
                                             rationale=RATIONALE),
            "no admission class": plan("develop", admission_class=None, rationale=RATIONALE),
            "no scope paths": plan("develop", allowed_paths=[], rationale=RATIONALE),
        }
        limit = lifecycle.budget_limit("failed_tasks", POLICY)
        for name, research in incomplete.items():
            with self.subTest(scope=name):
                record = planning(refresh="matching")
                new, staged = fold(record, copy.deepcopy(research))
                self.assertEqual(verb_of(staged), "reject_plan")
                self.assertEqual(engine.state_key(new), "planning.idle")
                self.assertEqual((new["refresh"], new["fork"]),
                                 (record["refresh"], record["fork"]))
                self.assertEqual(new["budget"]["failed_tasks"], 1)
                # The next complete plan returns to the recorded fork.
                again = planning(refresh="matching", attempts=1)
                readmitted, staged = fold(again, copy.deepcopy(DECISIONS["develop"]))
                self.assertEqual(verb_of(staged), "admit_development")
                self.assertEqual(engine.state_key(readmitted), "development.fix_needed")
                self.assertTrue(readmitted["scope_coverage_complete"])
                self.assertEqual(readmitted["fork"], record["fork"])
                # An accepted plan starts `failed_tasks` again.
                self.assertEqual(readmitted["budget"]["failed_tasks"], 0)
                # The rejection that spends the counter waits for a human.
                spent = planning(refresh="matching", attempts=limit - 1)
                _rejected, waiting = reject_then_wait(self, spent, copy.deepcopy(research))
                self.assertEqual((waiting["refresh"], waiting["fork"]),
                                 (record["refresh"], record["fork"]))

    def test_a_result_outside_the_running_planning_is_never_folded_by_the_plan(self):
        record = planning()
        for state in ("planning.idle", "planning.waiting_human"):
            phase, activity = state.split(".")
            moved = dict(record, phase=phase, activity=activity)
            with self.subTest(state=state), self.assertRaises(engine.TransitionError):
                tick_module.fold_plan(moved, result(moved, DECISIONS["develop"]), now=NOW,
                                       policy=POLICY, worker_run_id="77")

    def test_the_ledger_states_what_each_decision_did(self):
        for decision, override in (("park", OVERRIDE), ("close", OVERRIDE), ("park", None),
                                   ("develop", None)):
            record = planning(override=override)
            new, staged = fold(record, copy.deepcopy(DECISIONS[decision]))
            event = dict([r for kind, r in staged if kind == "events"][0], sequence=5)
            body = status_ledger.render(event, new, "https://github.com/run")
            with self.subTest(decision=decision, override=bool(override)):
                self.assertIn(status_ledger.table_message(event, new), body)
                self.assertIn(f"`{event['kind']}` by the Result of a requested task", body)
                if decision == "park" and override:
                    self.assertIn("Admission override: class", body)
                if decision == "close" and override:
                    self.assertIn("override was not applied", body)


class TestPlanDecisionReadings(unittest.TestCase):
    """What a park decided by the plan records, and what a partial or
    uncovering admission override does."""

    HOSTILE = "@everyone **pwned** [x](http://evil.example) <!-- hidden -->"

    def test_the_rationale_of_a_park_is_stored_and_never_rendered(self):
        for refresh in REFRESHES:
            with self.subTest(refresh=refresh):
                record = planning(refresh=refresh)
                new, staged = fold(record, plan("park", rationale=self.HOSTILE))
                self.assertEqual(verb_of(staged), "park_planning")
                self.assertEqual(new["parked_reason"], self.HOSTILE)
                event = dict([r for kind, r in staged if kind == "events"][0], sequence=5)
                self.assertEqual(set(event["details"]),
                                 {"verb", "from_state", "to_state", "decision", "evidence_id"})
                body = status_ledger.render(event, new, "https://github.com/run")
                # The reason is shown once, as readable Markdown: nothing in it
                # notifies, links to another site, or is an HTML comment.
                shown = body.split("<details>")[0]
                self.assertIn("- Reason: [`@everyone`](https://github.com/everyone) **pwned** x hidden.", shown)
                self.assertNotIn("evil.example", body)
                for fragment in ("@everyone", "pwned", "hidden"):
                    self.assertEqual(shown.count(fragment), 1, fragment)
                    self.assertNotIn(fragment, body.split("<details>")[1])
                self.assertEqual(body.count("<!--"), 1)       # the ledger marker only
                long = dict(new, parked_reason="word " * 100 + " ghp_" + "a1B2" * 9)
                text = status_ledger.render(event, long, "https://github.com/run")
                self.assertNotIn("ghp_", text)
                reason = next(line for line in text.splitlines() if line.startswith("- Reason: "))
                # Whole, with the credential redacted.
                self.assertIn("word " * 99 + "word", reason)
                self.assertNotIn("\u2026", reason)

    def test_a_park_records_the_first_short_reason_of_the_plan_whole(self):
        research = plan("park", rationale="A long rationale. " * 60)
        why = "PyPI wheels are built in a separate repository, so no change here ships one. " * 2
        research["proposal"]["why"] = [why[:240], "Another reason."]
        new, staged = fold(planning(), research)
        self.assertEqual(new["parked_reason"], " ".join(why[:240].split()))
        event = dict([r for kind, r in staged if kind == "events"][0], sequence=5)
        shown = status_ledger.render(event, new, "https://github.com/run").split("<details>")[0]
        self.assertIn("- Reason: " + " ".join(why[:240].split()) + "\n", shown)

    def test_an_empty_rationale_parks_with_a_fixed_reason(self):
        new, staged = fold(planning(), plan("park", rationale=""))
        self.assertEqual((verb_of(staged), new["parked_reason"]),
                         ("park_planning", "the plan decided park"))

    def test_a_partial_override_waits_for_a_human_and_park_then_refresh_exits(self):
        limit = lifecycle.budget_limit("failed_tasks", POLICY)
        record = planning(override=OVERRIDES["class_only"], attempts=limit - 1)
        _rejected, waiting = reject_then_wait(self, record, copy.deepcopy(DECISIONS["park"]))
        self.assertEqual(waiting["admission_override"], OVERRIDES["class_only"])
        parked = apply_command(waiting, commands.parse('/upstreaming park reason="partial"'))
        self.assertTrue(parked.accepted, parked.reason)
        self.assertEqual(engine.state_key(parked.record), "parked.idle")
        refreshed = apply_command(parked.record, commands.parse(
            f'/upstreaming refresh revision={parked.record["revision"]} '
            'class=optimized_backend paths="src/*,setup.py" reason="reviewed"'))
        self.assertTrue(refreshed.accepted, refreshed.reason)
        self.assertEqual(engine.state_key(refreshed.record), "queued.idle")
        override = refreshed.record["admission_override"]
        self.assertEqual((override["class"], override["paths"]),
                         ("optimized_backend", ["src/*", "setup.py"]))

    def test_an_override_that_does_not_cover_the_plan_lets_repair_extend_the_scope(self):
        """The override's paths are the human's scope: a plan coverage they
        miss does not refuse them, it is recorded false, and later repair
        task may add exact, safe paths the trusted publisher checks."""
        new, staged = fold(planning(override=dict(OVERRIDE, paths=["setup.py"])),
                           copy.deepcopy(DECISIONS["park"]))
        self.assertEqual(verb_of(staged), "admit_development")
        self.assertFalse(new["scope_coverage_complete"])
        self.assertEqual(new["scope_paths"], ["setup.py"])
        repair = dict(new, phase="development", activity="agent_running")
        repair["active_task"] = {"task": "development_repair", "reason_ids": [],
                                 "requested_at": NOW, "revision": new["revision"],
                                 "dedupe_key": "repair", "deadline_at": NOW, "generation": 0,
                                 "attempt": 1, "launched_at": None,
                                 "feedback_evidence_ids": []}
        node = task_node(tasks.request_from_active(repair), repair, allowed_paths=new["scope_paths"], context={})
        self.assertTrue(node["payload"]["legacy_scope_extension"])


class TestCloseConfirmedFromPyPI(unittest.TestCase):
    """A decision close is taken only when PyPI, read by the reconciler,
    confirms it; the reason is derived, never taken from the plan."""

    def test_pure_python_wheels_only_close_with_no_work(self):
        new, staged = fold(planning(), copy.deepcopy(DECISIONS["close"]),
                           pypi=Reader({"proj": PURE}))
        self.assertEqual(verb_of(staged), "close_planning")
        self.assertEqual((engine.state_key(new), new["terminal_reason"]),
                         ("closed.idle", "no_work"))

    def test_an_unconfirmed_close_is_rejected_and_charges_failed_tasks(self):
        for name, documents in (("x86_64 only", {"proj": X86_ONLY}), ("no project", {})):
            with self.subTest(pypi=name):
                record = planning(override=OVERRIDE, refresh="matching")
                new, staged = fold(record, copy.deepcopy(DECISIONS["close"]),
                                   pypi=Reader(documents))
                event = [r for kind, r in staged if kind == "events"][0]
                self.assertEqual(verb_of(staged), "reject_plan")
                self.assertEqual(engine.state_key(new), "planning.idle")
                self.assertEqual(new["revision"], record["revision"] + 1)
                self.assertEqual(new["budget"]["failed_tasks"], 1)
                self.assertIsNone(new["terminal_reason"])
                self.assertEqual(sorted(r["kind"] for kind, r in staged if kind == "evidence"),
                                 ["plan", "worker_report"])
                self.assertEqual((new["admission_override"], new["refresh"]),
                                 (record["admission_override"], record["refresh"]))
                self.assertTrue(event["details"]["why"].startswith(
                    "PyPI does not confirm the decision close: "), event["details"]["why"])

    def test_an_unconfirmed_close_that_spends_failed_tasks_waits_for_a_human(self):
        limit = lifecycle.budget_limit("failed_tasks", POLICY)
        rejected, waiting = reject_then_wait(
            self, planning(attempts=limit - 1), copy.deepcopy(DECISIONS["close"]),
            pypi=Reader({"proj": X86_ONLY}))
        self.assertIsNone(rejected["terminal_reason"])
        self.assertIsNone(waiting["terminal_reason"])

    def test_the_reader_is_called_for_a_decision_close_only(self):
        for decision in ("develop", "park", "unknown_decision", "no_plan"):
            with self.subTest(decision=decision):
                reader = Reader()
                fold(planning(), copy.deepcopy(DECISIONS[decision]), pypi=reader)
                self.assertEqual(reader.calls, [])

    def test_packages_of_other_registries_never_confirm_a_close(self):
        """The recorded packages may name any registry: an npm or Go module
        name is never read from PyPI, and a same-named PyPI project of
        another repository confirms nothing."""
        for names, documents in (
                (["@example/proj"], {}),
                (["github.com/example/proj"], {}),
                (["proj"], {"proj": pypi_document("2.4.1", "proj-2.4.1-py3-none-any.whl",
                                                  source="https://github.com/someone/proj")}),
                (["proj"], {"proj": dict(PURE, info={"version": "2.4.1"})})):
            with self.subTest(names=names):
                record = planning()
                record["distributions"] = names
                reader = Reader(documents)
                new, staged = fold(record, copy.deepcopy(DECISIONS["close"]), pypi=reader)
                self.assertEqual(verb_of(staged), "reject_plan")
                self.assertIsNone(new["terminal_reason"])
                self.assertEqual(reader.calls, [n for n in names if "/" not in n and "@" not in n])

    def test_a_develop_plan_of_a_go_project_is_admitted(self):
        record = planning()
        record["distributions"] = []
        research = plan("develop", allowed_paths=[".goreleaser.yaml", "internal/arch/*"],
                        admission_class="architecture_correctness",
                        covered=(".goreleaser.yaml", "internal/arch/riscv64.go"))
        research["project"] = {"languages": ["Go"], "build_systems": ["go", "goreleaser"],
                               "build_and_test": "go build ./... and go test ./... in CI.",
                               "release_channels": [], "riscv64_toolchain": "Go supports GOARCH=riscv64."}
        reader = Reader()
        new, staged = fold(record, research, pypi=reader)
        self.assertEqual(verb_of(staged), "admit_development")
        self.assertEqual(engine.state_key(new), "development.fix_needed")
        self.assertEqual((new["admission_class"], new["scope_paths"]),
                         ("architecture_correctness", [".goreleaser.yaml", "internal/arch/*"]))
        self.assertEqual(reader.calls, [])

    def test_no_recorded_distribution_rejects_without_a_read(self):
        record = planning()
        record["distributions"] = []
        reader = Reader()
        new, staged = fold(record, copy.deepcopy(DECISIONS["close"]), pypi=reader)
        self.assertEqual(verb_of(staged), "reject_plan")
        self.assertEqual(reader.calls, [])

    def test_a_failed_read_skips_the_tick_and_the_same_result_closes_later(self):
        record = planning()
        with self.assertRaises(collect.CollectError):
            fold(record, copy.deepcopy(DECISIONS["close"]),
                 pypi=Reader(error=collect.CollectError("PyPI proj: HTTP 503")))
        publication = result(record, copy.deepcopy(DECISIONS["close"]))

        def tick(reader):
            snapshot = tick_module.Snapshot({"c": copy.deepcopy(record)}, {}, {})
            return tick_module.tick(None, snapshot, policy=POLICY,
                                  now=datetime.fromisoformat("2026-11-23T10:00:00+00:00"),
                                  publications=[copy.deepcopy(publication)],
                                  observe=False, task_runs=[], 
                                  pypi=reader)

        failed = tick(Reader(error=collect.CollectError("PyPI proj: HTTP 503")))
        self.assertEqual(failed.staged, [])
        self.assertEqual([entry["contribution"] for entry in
                          failed.report["skipped_contributions"]],
                         [record["contribution_id"]])
        closed = tick(Reader())
        records = [r for kind, r in closed.staged if kind == "contributions"]
        self.assertEqual((engine.state_key(records[-1]), records[-1]["terminal_reason"]),
                         ("closed.idle", "already_released"))
        self.assertIn(5, records[-1]["processed_results"])


class ForkApi:
    """The reads of the fork and its development branch the reconciler makes
    before `provision_fork` is taken."""

    def __init__(self, head=SHA_C):
        self.head = head

    def get(self, path):
        if path == f"/repos/{FORK['name']}":
            return {"id": 2, "full_name": FORK["name"], "parent": {"id": 1}}
        if path == f"/repos/{FORK['name']}/branches/riscv64-dev":
            return {"name": "riscv64-dev",
                    "commit": {"sha": self.head, "commit": {"tree": {"sha": "d" * 40}},
                               "parents": []}}
        raise collect.CollectError(f"GET {path}: HTTP 404")


class TestOverrideEndToEnd(unittest.TestCase):
    """A plan park, `refresh class= paths=` from `parked.idle`, the fork
    provisioned again before the new planning, a planning that decides park
    again, and the admission that the recorded override makes: development
    begins on the recorded fork with the override's class and paths."""

    def tick(self, record, publications=(), comments=(), now="2026-11-23T10:00:00+00:00",
             api=None, provision=None):
        snapshot = tick_module.Snapshot({"c": copy.deepcopy(record)}, {}, {})
        out = tick_module.tick(api, snapshot, policy=POLICY, now=datetime.fromisoformat(now),
                             publications=list(publications), comments=list(comments), observe=False,
                             task_runs=[], act=helpers.act(helpers.provisions(provision)),
                             upstream_snapshots={"example/proj": SOURCE})
        staged = [r for kind, r in out.staged if kind == "contributions"]
        return (staged[-1] if staged else record), out

    def test_park_override_provision_admit(self):
        record = planning()
        parked, staged = fold(record, copy.deepcopy(DECISIONS["park"]))
        self.assertEqual(engine.state_key(parked), "parked.idle")
        lines = status_ledger._command_lines(parked)
        self.assertTrue(any(line.startswith("/upstreaming refresh revision=4 class=")
                            for line in lines), lines)
        self.assertFalse(any(line.startswith("/upstreaming resume") for line in lines), lines)
        resumed = apply_command(parked, commands.parse(
            '/upstreaming refresh revision=4 class=optimized_backend paths="src/*,setup.py" '
            'reason="reviewed"'))
        self.assertEqual((resumed.verb, engine.state_key(resumed.record)),
                         ("restart_generation", "queued.idle"))
        self.assertEqual(resumed.record["admission_override"], OVERRIDE)
        # A clean generation names no fork: the controller reads it again.
        self.assertIsNone(resumed.record["fork"])
        # The new generation provisions before it plans.
        provisioning_, out = self.tick(resumed.record)
        self.assertEqual(engine.state_key(provisioning_), "queued.provisioning")
        self.assertEqual(kinds_of(out), ["begin_provisioning"])
        outcome = {"contribution_id": provisioning_["contribution_id"],
                   "revision": provisioning_["revision"], "base_sha": SHA_C,
                   "status": "provisioned", "failure": None, "run_id": "91"}
        # A readback whose development branch is not at the base leaves the
        # request where it is, as a temporary failure the next pass works on
        # again.
        moved, out = self.tick(provisioning_, api=ForkApi(head=SHA_A), provision=outcome)
        self.assertEqual(engine.state_key(moved), "queued.provisioning")
        self.assertEqual(kinds_of(out), ["record_provisioning_failure"])
        self.assertEqual(out.report["provisioning"],
                         [{"contribution": record["contribution_id"], "status": "temporary",
                           "failure": "readback", "folded": True}])
        self.assertEqual(moved["budget"]["github_failures"]["count"], 1)
        # The fork read back exactly: the record names it, with the branch at
        # the base, and the planning of the new generation is requested.
        running, out = self.tick(moved, api=ForkApi(), provision=outcome)
        self.assertEqual(kinds_of(out)[0], "provision_fork")
        self.assertEqual(out.report["provisioning"],
                         [{"contribution": record["contribution_id"], "status": "provisioned",
                           "failure": None, "folded": True}])
        self.assertEqual(running["fork"], FRESH_FORK)
        # The count of failed passes ends with the fork.
        self.assertEqual(running["budget"]["github_failures"],
                         lifecycle.fresh_github_failures())
        if engine.state_key(running) == "planning.idle":
            running, out = self.tick(running)
        self.assertEqual(engine.state_key(running), "planning.agent_running")
        task = {"contribution_id": running["contribution_id"], "revision": running["revision"],
                "generation": running["generation"],
                "dedupe_key": running["active_task"]["dedupe_key"], "task": "planning"}
        publication = dict(result(running, copy.deepcopy(DECISIONS["park"])), task=task,
                           publication_artifact_id=6)
        final, out = self.tick(running, [publication])
        kinds = kinds_of(out)
        self.assertEqual(kinds[:2], ["admit_development", "request_patch"])
        admission = [r for kind, r in out.staged if kind == "events"][0]
        self.assertEqual(admission["details"]["to_state"], "development.fix_needed")
        admitted = final
        self.assertEqual((admitted["admission_class"], admitted["scope_paths"],
                          admitted["admission_override"]),
                         ("optimized_backend", ["src/*", "setup.py"], None))
        self.assertEqual(admitted["fork"], FRESH_FORK)
        self.assertNotIn("provision_requests", out.report)
        # A patch task on the recorded fork is due at once.
        self.assertEqual(engine.state_key(final), "development.agent_running")
        self.assertEqual(final["fork"]["name"], "riseproject-upstreaming/proj")
        effect = out.report["requested_effects"][0]
        self.assertEqual((effect["task"], effect["expected_head"]),
                         ("development_patch", SHA_C))


def kinds_of(out) -> list[str]:
    return [r["kind"] for kind, r in out.staged if kind == "events"]


if __name__ == "__main__":
    unittest.main()
