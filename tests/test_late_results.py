# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""A worker Result that matches no request of the record.

The table's ``record_late_effect`` applies in every state: a Result that does
not match the current generation, revision, and a requested task is recorded and
never folded. ``park`` and ``pause`` clear the requested task without a
revision bump (``abandon`` then closes a parked contribution), so the Result of the task they stopped
carries the record's own revision. It must be recorded, change nothing, and
never stop the tick.

A Result whose worker run pushed is late like any other once the task is
stopped: a head it pushed is recorded by head observation, and the stop never
keeps a later resume from applying.
"""

from __future__ import annotations

import contextlib
import copy
import io
import itertools
import unittest
from datetime import datetime, timedelta
from unittest import mock

import capacity
import collect
import commands
import engine
import lifecycle
import reconcile
import schemas
from tests import helpers
from tests.helpers import NOW, OWNER, SHA_A, SHA_B, apply_command, contribution, policy

T = datetime.fromisoformat("2026-11-23T09:00:00+00:00")
POLICY = policy()
WRITES = policy(read_only=False)


def _plan(decision):
    coverage = [{"area": area, "paths": ["a"] if area == "build" else [], "assessment": "x" * 20}
                for area in ("build", "test", "release", "packaging", "documentation",
                             "native_sources")]
    return {"proposal": {"decision": decision, "rationale": "r",
                         "admission_class": "configuration_integration", "allowed_paths": ["a"],
                         "path_coverage": coverage}}


# One Result of every outcome status the push job and the queue produce, the
# outcome `proposal` that no job produces any more, and the outcomes of the
# separate publication job of an earlier pipeline.
RESULTS = {
    "pushed": {"status": "pushed", "head": SHA_B, "check": {"status": "accepted"},
               "changed_files": ["a"]},
    "pushed_rejected": {"status": "pushed", "head": SHA_B,
                        "check": {"status": "rejected", "stage": "review_loop", "reason": "P0"}},
    "push_failed": {"status": "push_failed", "head": SHA_B, "reason": "x"},
    "published": {"status": "published", "candidate": SHA_B},
    "uncertain": {"status": "uncertain"},
    "proposal": {"status": "proposal"},
    "no_change": {"status": "no_change"},
    "rejected_validation": {"status": "rejected", "failure_class": "validation", "reason": "x"},
    "rejected_stale": {"status": "rejected", "failure_class": "stale", "reason": "x"},
    "infra_error": {"status": "infra_error", "failure_class": "infrastructure", "reason": "x"},
    "worker_blocked": {"status": "worker_blocked", "reason": "x", "proposal": {}},
    "planning_without_plan": {"status": "planning"},
    "planning_develop": {"status": "planning", "plan": _plan("develop")},
    "planning_park": {"status": "planning", "plan": _plan("park")},
    # Every Result here is late. `tick` patches PyPI to have no project, so no
    # test reaches the network, and a close folded here would be rejected.
    "planning_close": {"status": "planning", "plan": _plan("close")},
}

WORK = {"dedupe_key": "example--proj/12@0:development_repair", "task": "development_repair",
        "revision": 0, "attempt": 1, "requested_at": NOW,
        "deadline_at": "2026-11-24T09:00:00+00:00", "launched_at": None, "reason_ids": [], "generation": 0, "feedback_evidence_ids": []}
UPSTREAM_PR = {"id": 9, "number": 9, "url": "https://github.com/example/proj/pull/9",
               "head_repository_id": 2, "head_ref": "riscv64", "head_sha": SHA_A,
               "base_ref": "main", "registered_by": OWNER}
MERGE = {"merge_sha": "c" * 40, "merged_at": "2026-11-20T09:00:00+00:00", "target_ref": "main",
         "evidence_id": "merge-1"}
FEEDBACK = {"review_ids": [77], "comment_ids": [], "conversation_comment_ids": [],
            "reviews": [{"id": 77, "body": "x"}], "comments": [], "conversation_comments": [],
            "inquiry_comment_ids": [], "inquiry_conversation_comment_ids": [],
            "inquiry_comments": [], "inquiry_conversation_comments": []}


def identity(record):
    """The task identity a Result of ``record`` carries back: that of the
    task it holds, else that of the task ``running`` held before a stop
    cleared it."""
    held_task = record.get("active_task") or {}
    generation = held_task.get("generation", record.get("generation", 0))
    if held_task.get("dedupe_key"):
        return {"generation": generation, "dedupe_key": held_task["dedupe_key"]}
    task = "planning" if record.get("phase") == "planning" else "development_repair"
    return {"generation": generation, "dedupe_key": f"{record['contribution_id']}@0:{task}"}


def publication(record, name, artifact_id=999):
    return dict(RESULTS[name],
                task={"contribution_id": record["contribution_id"], "revision": record["revision"],
                      **identity(record)},
                worker_run_id="555", publication_artifact_id=artifact_id, operation=None,
                artifact=None)


def ci_snapshot(head, verdict):
    status = "in_progress" if verdict == "pending" else "completed"
    conclusion = {"passed": "success", "failed": "failure", "pending": None}[verdict]
    run = {"id": 777, "head_sha": head, "run_attempt": 1, "status": status,
           "conclusion": conclusion, "workflow_id": 1, "event": "pull_request",
           "path": ".github/workflows/lint.yml"}
    jobs = [{"id": 1, "run_id": 777, "name": "Build - ubuntu-24.04-riscv (riscv64)",
             "status": status, "conclusion": conclusion, "started_at": "x",
             "labels": ["ubuntu-24.04-riscv"]}]
    return collect.CiSnapshot(repository={"id": 2, "full_name": "riseproject-upstreaming/proj"},
                              head_sha=head, runs=[run], jobs_by_run={777: jobs},
                              artifacts_by_run={})


def tick(record, publications=(), *, observe=False, verdict="pending", head=SHA_A, feedback=None,
         capacity_ok=True, policy=POLICY, now=T, comments=()):
    snapshot = reconcile.Snapshot({"c": copy.deepcopy(record)}, {}, {}, {})
    upstream = {"id": UPSTREAM_PR["id"], "number": UPSTREAM_PR["number"], "state": "open",
                "merged": False, "merged_at": None, "merge_commit_sha": None, "base_ref": "main",
                "base_repository_id": 1, "head_ref": "riscv64", "head_sha": head,
                "head_repository_id": 2}
    with mock.patch("observe_ci.collect.branch_head", return_value={"head": head}), \
            mock.patch("observe_ci.collect.development_review_feedback", return_value=feedback), \
            mock.patch("observe_ci.collect.upstream_review_feedback", return_value=feedback), \
            mock.patch("observe_ci.collect.upstream_pull", return_value=upstream), \
            mock.patch("observe_ci.collect.pypi_project", return_value=None), \
            mock.patch("observe_ci.collect.github_releases", return_value=[]), \
            mock.patch("observe_ci.collect.ci_snapshot", return_value=ci_snapshot(head, verdict)), \
            contextlib.redirect_stderr(io.StringIO()):
        return reconcile.tick(helpers.NoReadApi() if observe else None, snapshot, policy=policy, now=now,
                              publications=list(publications), comments=list(comments),
                              pressure=capacity.Pressure(ok=capacity_ok, reason="none"),
                              observe=observe,
                              task_runs=[])


def final(output, record):
    staged = [r for kind, r in output.staged if kind == "contributions"]
    return staged[-1] if staged else record


def events(output):
    return [e for kind, e in output.staged if kind == "events"]


def running(phase):
    """A contribution whose worker runs."""
    task = "planning" if phase == "planning" else "development_repair"
    record = contribution(phase=phase, activity="agent_running", plan_evidence_id="plan-1",
                          scope_paths=["a"], scope_coverage_complete=True)
    if phase == "upstream_review":
        record["upstream_pr"] = copy.deepcopy(UPSTREAM_PR)
    record["active_task"] = dict(WORK, task=task, dedupe_key=f"example--proj/12@0:{task}")
    schemas.validate("contribution", record)
    return record


def stopped(phase, verb):
    """``running(phase)`` after a human stopped it with ``verb``, or ``None``
    where the table has no such stop."""
    record = running(phase)
    if verb == "abandon":
        # Only a parked contribution is abandoned.
        refused = apply_command(record, commands.parse('/upstreaming abandon reason="stop"'))
        assert not refused.accepted and "does not apply" in refused.reason, refused.reason
        parked = stopped(phase, "park")
        if parked is None:
            return None
        out = apply_command(parked, commands.parse('/upstreaming abandon reason="stop"'))
        assert out.accepted, out.reason
        return out.record
    out = apply_command(record, commands.parse(f'/upstreaming {verb} reason="stop"'))
    if (phase, verb) == ("upstream_review", "park"):
        # Nothing parks from upstream review but its human wait.
        assert not out.accepted and "does not apply" in out.reason, out.reason
        return None
    assert out.accepted, out.reason
    assert out.record["revision"] == record["revision"] and out.record["active_task"] is None
    return out.record


class TestResultAfterTheWorkWasStopped(unittest.TestCase):
    def assert_recorded_only(self, record, name):
        pub = publication(record, name)
        # Without capacity the tick requests no new task, so the record shows
        # exactly what the Result did to it.
        output = tick(record, [pub], capacity_ok=False)
        after = final(output, record)
        # Only the replay fence changes.
        self.assertEqual(dict(after, processed_results=[]),
                         dict(record, processed_results=[]))
        self.assertIn(999, after["processed_results"])
        late = events(output)
        self.assertEqual([e["kind"] for e in late], ["record_late_effect"])
        self.assertEqual((late[0]["from"], late[0]["to"], late[0]["revision_bumped"]),
                         ({}, {}, False))
        self.assertEqual(late[0]["cause"], {"type": "result", "id": "555"})
        state = engine.state_key(record)
        details = dict(late[0]["details"])
        self.assertTrue(details.pop("why").startswith("late Result"))
        # A Result that pushed may have left its head on the branch: its
        # report is stored when there is one (none here).
        pushed = pub["status"] in ("pushed", "published")
        if pushed:
            self.assertEqual(details.pop("report"), "absent")
        else:
            # The attempt of any other Result is recorded for the history of
            # the later tasks, with the reason it was not folded.
            self.assertEqual(details.pop("report_evidence_id"),
                             f"report-example--proj--12-r{record['revision']}-555")
        self.assertEqual(details,
                         {"verb": "record_late_effect", "from_state": state, "to_state": state,
                          "result_status": pub["status"], "task_revision": record["revision"],
                          "task_generation": pub["task"]["generation"],
                          "task_work": pub["task"]["dedupe_key"]})
        attempts = [e for k, e in output.staged if k == "evidence"]
        self.assertEqual([e["kind"] for e in attempts], [] if pushed else ["worker_report"])
        for attempt in attempts:
            self.assertEqual(attempt["data"]["verb"], "record_late_effect")
            self.assertEqual(attempt["data"]["result_status"], pub["status"])
            self.assertIsNone(attempt["data"]["head_after"])
        self.assertEqual(output.report["requested_effects"], [])
        self.assertTrue(output.report["publications"][0]["ignored"].startswith("late Result"))
        # The same artifact on the next tick: nothing is recorded again.
        again = tick(after, [pub], capacity_ok=False)
        self.assertEqual(events(again), [])
        self.assertEqual(final(again, after), after)

    def test_park_abandon_and_pause_during_running_task(self):
        # A pause from an `agent_running` state leads to the state in which
        # the task is due again.
        expected = {"park": "parked.idle", "abandon": "closed.idle",
                    "pause": {"planning": "planning.idle",
                              "development": "development.fix_needed",
                              "upstream_review": "upstream_review.fix_needed"}}
        for phase, verb in itertools.product(("planning", "development", "upstream_review"),
                                             ("park", "abandon", "pause")):
            record = stopped(phase, verb)
            if record is None:
                continue
            target = expected[verb]
            self.assertEqual(engine.state_key(record),
                             target[phase] if isinstance(target, dict) else target)
            for name in RESULTS:
                with self.subTest(phase=phase, verb=verb, result=name):
                    self.assert_recorded_only(record, name)

    def test_states_that_request_no_task(self):
        human = {"kind": "task_without_outcome", "requested_at": NOW, "reminded_at": None,
                 "escalated_at": None, "counter": None}
        records = {
            "queued.idle": contribution(phase="queued", activity="idle", fork=None),
            "release_wait.idle": contribution(phase="release_wait", activity="idle",
                                              upstream_pr=UPSTREAM_PR),
            "release_wait.waiting_human": contribution(
                phase="release_wait", activity="waiting_human", upstream_pr=UPSTREAM_PR,
                pending_human_action=human),
            "released.idle": contribution(phase="released", activity="idle",
                                          upstream_pr=UPSTREAM_PR),
            "parked.idle": contribution(phase="parked", activity="idle", parked_reason="x",
                                        previous_phase="development"),
            "closed.idle": contribution(phase="closed", activity="idle"),
        }
        for state, record in records.items():
            self.assertEqual(engine.state_key(record), state)
            # A stale task left on such a record does not make the Result match.
            for work in (None, WORK):
                rec = dict(record, active_task=copy.deepcopy(work))
                for name in RESULTS:
                    with self.subTest(state=state, work=bool(work), result=name):
                        if state == "queued.idle":
                            self.assert_recorded_before_planning_begins(rec, name)
                        else:
                            self.assert_recorded_only(rec, name)

    def test_working_state_without_matching_task(self):
        for phase, activity in (("development", "fix_needed"), ("development", "waiting_ci"),
                                ("upstream_review", "fix_needed")):
            record = contribution(phase=phase, activity=activity, plan_evidence_id="plan-1")
            if phase == "upstream_review":
                record["upstream_pr"] = copy.deepcopy(UPSTREAM_PR)
            other = dict(record, active_task=dict(WORK, revision=7))
            for rec, name in itertools.product((record, other), RESULTS):
                with self.subTest(state=engine.state_key(rec), work=bool(rec["active_task"]),
                                  result=name):
                    self.assert_recorded_only(rec, name)

        idle = contribution(phase="planning", activity="idle")
        for name in RESULTS:
            with self.subTest(state="planning.idle", result=name):
                self.assert_recorded_before_new_task(idle, name)

    def assert_recorded_before_planning_begins(self, record, name):
        """A request in `queued.idle` begins its provisioning in the tick
        that records the Result, in a commit of its own, and requests no task
        in it. Nothing of the Result reaches the record."""
        output = tick(record, [publication(record, name)])
        after = final(output, record)
        self.assertEqual([e["kind"] for e in events(output)],
                         ["record_late_effect", "begin_provisioning"])
        self.assertEqual(engine.state_key(after), "queued.provisioning")
        self.assertEqual(output.report["requested_effects"], [])
        self.assertEqual(dict(after, activity="idle", processed_results=[]),
                         dict(record, processed_results=[], updated_at=after["updated_at"]))
        self.assertEqual(after["processed_results"], [999])

    def assert_recorded_before_new_task(self, record, name):
        """Where a planning run is due, the same tick requests it after the
        Result is recorded. Nothing of the Result reaches the record."""
        output = tick(record, [publication(record, name)])
        after = final(output, record)
        self.assertEqual([e["kind"] for e in events(output)][:1], ["record_late_effect"])
        self.assertEqual(engine.state_key(after), "planning.agent_running")
        self.assertEqual((after["active_task"]["task"], after["revision"]),
                         ("planning", record["revision"]))
        self.assertEqual(
            (after["plan_evidence_id"],
             after["pending_human_action"], after["budget"], after["processed_results"]),
            (None, None,
             dict(record["budget"], attempts_used=record["budget"]["attempts_used"] + 1), [999]))
        # The attempt of a Result that pushed nothing is recorded for the
        # history of the later tasks.
        self.assertEqual(
            [e["kind"] for k, e in output.staged if k == "evidence"],
            [] if RESULTS[name]["status"] in ("pushed", "published") else ["worker_report"])

    def test_requested_task_and_pushed_result_still_fold(self):
        record = running("development")
        # The controller reads the branch at the head the Result names.
        output = tick(record, [publication(record, "pushed")], head=SHA_B)
        self.assertEqual([e["kind"] for e in events(output)], ["record_pushed_patch"])
        self.assertEqual((final(output, record)["activity"], final(output, record)["active_task"]),
                         ("waiting_ci", None))
        # A push that failed a check made after it returns to repair from it.
        output = tick(record, [publication(record, "pushed_rejected")], head=SHA_B,
                      capacity_ok=False)
        self.assertEqual([e["kind"] for e in events(output)], ["reject_pushed_patch"])
        after = final(output, record)
        self.assertEqual((after["activity"], after["fork"]["head_sha"]), ("fix_needed", SHA_B))

    def test_a_result_of_task_of_another_phase_is_late(self):
        """Each phase requests its own task only (`reconcile.TASK_PHASE`)."""
        import submission
        development = running("development")
        planning = running("planning")
        planning_task = dict(planning["active_task"])
        cases = (
            # A task the record holds whose task belongs to another phase.
            ("A planning task in development", dict(development, active_task=planning_task),
             "published", "late Result: the planning task is not requested in the development phase"),
            ("A patch task in upstream review",
             dict(running("upstream_review"), active_task=dict(WORK)), "published",
             "late Result: the development_repair task is not requested in the upstream_review "
             "phase"),
            # A plan outside planning, and any other Result in planning.
            ("a plan in development", development, "planning",
             "late Result: a planning Result has no row in the development phase"),
            ("a patch in planning", planning, "published",
             "late Result: a published Result has no row in the planning phase"),
            # A submission Result outside handoff.
            ("a submission rewrite in development", development, submission.REWRITE,
             "late Result: a submission rewrite has no row in the development phase"),
        )
        for name, record, status, why in cases:
            with self.subTest(case=name):
                pub = dict(publication(record, "published"), status=status)
                if record.get("active_task"):
                    pub["task"] = dict(pub["task"], dedupe_key=record["active_task"]["dedupe_key"],
                                       generation=record["active_task"]["generation"])
                self.assertEqual(reconcile.result_mismatch(record, pub), why)
        # The event names why.
        record = dict(development, active_task=planning_task)
        pub = dict(publication(record, "published"),
                   task=dict(publication(record, "published")["task"],
                             dedupe_key=planning_task["dedupe_key"]))
        output = tick(record, [pub], capacity_ok=False)
        [late] = events(output)
        self.assertEqual((late["kind"], late["details"]["why"]),
                         ("record_late_effect", "late Result: the planning task is not requested in "
                                                "the development phase"))

    def test_task_held_where_no_row_folds_a_result_is_late(self):
        """Only a state with a Result row folds a Result: a task a record holds
        in any other state has no row for its Result."""
        dev = running("development")
        review = running("upstream_review")
        records = {
            "development.fix_needed": dict(dev, activity="fix_needed"),
            "development.waiting_ci": dict(dev, activity="waiting_ci"),
            "upstream_review.fix_needed": dict(review, activity="fix_needed"),
        }
        for state, record in records.items():
            self.assertEqual(engine.state_key(record), state)
            for name in RESULTS:
                with self.subTest(state=state, result=name):
                    pub = publication(record, name)
                    why = reconcile.result_mismatch(record, pub)
                    if name.startswith("planning"):
                        self.assertTrue(why.startswith("late Result"), why)
                    else:
                        self.assertEqual(
                            why, f"late Result: {state} has no row that folds a Result")
                    self.assert_recorded_only(record, name)

    def test_the_event_keeps_the_state(self):
        details = {"result_status": "published", "task_revision": 0}
        for record in (contribution(phase="parked", activity="idle", parked_reason="x",
                                    previous_phase="development"),
                       contribution(phase="upstream_review", activity="waiting_ci",
                                    upstream_pr=copy.deepcopy(UPSTREAM_PR))):
            state = engine.state_key(record)
            event = engine.record_late_effect(record, policy=POLICY, now=NOW, cause_id="555",
                                              details=details)
            schemas.validate("event", event)
            self.assertEqual((event["kind"], event["cause"], event["from"], event["to"]),
                             ("record_late_effect", {"type": "result", "id": "555"}, {}, {}))
            self.assertEqual(event["details"], {"verb": "record_late_effect", "from_state": state,
                                                "to_state": state, **details})


def command(record, body):
    return apply_command(record, commands.parse(body))


class TestStoppedAndUnrequestedResults(unittest.TestCase):
    def test_recovered_worker_blocker_is_recorded_once(self):
        # The rejected proposal of run 555 is recorded; its blocker report for
        # an older revision is collected on every tick.
        record = contribution(activity="fix_needed", revision=3, plan_evidence_id="plan-1")
        blocker = dict(publication(record, "worker_blocked"),
                       task={"contribution_id": record["contribution_id"], "revision": 2})
        kinds = []
        for index in range(4):
            output = tick(record, [copy.deepcopy(blocker)], capacity_ok=False,
                          now=T + timedelta(minutes=10 * index))
            record = final(output, record)
            kinds.append([e["kind"] for e in events(output)])
            # The attempt is recorded once, with the late effect.
            self.assertEqual([e["kind"] for k, e in output.staged if k == "evidence"],
                             ["worker_report"] if index == 0 else [])
        self.assertEqual(kinds, [["record_late_effect"], [], [], []])
        self.assertEqual((engine.state_key(record), record["revision"],
                          record["processed_results"]),
                         ("development.fix_needed", 3, [999]))

    def test_task_state_without_recorded_task_folds_nothing(self):
        """Without a requested task no Result matches, at any revision. The
        record breaks its state (`agent_running` requires a task): the tick
        stops it first, as the heal of a broken record, and the Result is
        late."""
        for phase in ("development", "upstream_review"):
            record = contribution(phase=phase, activity="agent_running", revision=3,
                                  plan_evidence_id="plan-1")
            if phase == "upstream_review":
                record["upstream_pr"] = copy.deepcopy(UPSTREAM_PR)
            for name, revision in itertools.product(RESULTS, (2, 3)):
                with self.subTest(phase=phase, result=name, revision=revision):
                    result = dict(publication(record, name),
                                  task={"contribution_id": record["contribution_id"],
                                        "revision": revision})
                    output = tick(record, [result], capacity_ok=False)
                    self.assertEqual([e["kind"] for e in events(output)],
                                     ["pause_on_processing_error", "record_late_effect"])
                    after = final(output, record)
                    self.assertTrue(after["paused"])
                    self.assertTrue(after["paused_reason"].startswith(
                        f"invariant_violation: {phase}.agent_running requires task"))
                    self.assertEqual(after["revision"], record["revision"])


class TestNoReachableRecordStopsTheTick(unittest.TestCase):
    """Every admitted state, with and without a stop flag and a requested task,
    against every Result and every CI observation: the tick always returns
    and leaves the record in an admitted state."""

    def records(self):
        states = sorted(set(lifecycle.LIFECYCLE))
        for state, flag, work in itertools.product(states, (None, "paused"), (False, True)):
            phase, activity = state.split(".")
            record = contribution(phase=phase, activity=activity, plan_evidence_id="plan-1",
                                  scope_paths=["a"], scope_coverage_complete=True)
            if phase == "queued":
                record["fork"] = None
            if phase in ("upstream_review", "release_wait", "released"):
                record["upstream_pr"] = copy.deepcopy(UPSTREAM_PR)
            if phase in ("release_wait", "released"):
                record["merge"] = dict(MERGE)
            if flag == "paused":
                record.update(paused=True, paused_at=NOW, paused_by="human")
            if work:
                record["active_task"] = copy.deepcopy(WORK)
            if activity == "waiting_human" and not flag:
                record["pending_human_action"] = {
                    "kind": "task_failed", "requested_at": NOW, "reminded_at": None,
                    "escalated_at": None, "counter": None}
            if phase == "parked":
                record.update(parked_reason="x", previous_phase="development")
            if schemas.errors("contribution", record) or engine.state_problem(record):
                continue                    # not a record the controller admits
            if state != lifecycle.SUBMISSION_PREPARING:
                yield f"{state}|{flag}|work={work}", record
                continue
            # One state for four steps: the record of each of them.
            held = {}
            for step, (name, value) in zip(lifecycle.SUBMISSION_STEP_ORDER, (
                    (None, None), *zip(lifecycle.SUBMISSION_PROGRESS,
                                       ("rewrite-1", SHA_B, "ci-1-2-1")))):
                if name:
                    held[name] = value
                at_step = dict(copy.deepcopy(record), **held)
                self.assertEqual(lifecycle.submission_step(at_step), step)
                self.assertEqual(schemas.errors("contribution", at_step), [])
                yield f"{state}:{step}|{flag}|work={work}", at_step

    def test_every_result_and_observation(self):
        observations = list(itertools.product(("passed", "failed", "pending"), (SHA_A, SHA_B),
                                              (None, FEEDBACK)))
        count = 0
        for key, record in self.records():
            cases = [((publication(record, name),), {"observe": True}) for name in RESULTS]
            cases += [((), {"observe": True, "verdict": v, "head": h, "feedback": f})
                      for v, h, f in observations]
            for pubs, kwargs in cases:
                label = pubs[0]["status"] if pubs else "ci"
                with self.subTest(record=key, case=label, **{k: bool(v) if k == "feedback" else v
                                                             for k, v in kwargs.items()}):
                    after = final(tick(record, pubs, **kwargs), record)
                    self.assertIsNone(engine.state_problem(after))
                    count += 1
        self.assertGreater(count, 2000)

    # One function of every step of the tick that works on one contribution.
    INJECTIONS = {
        "publication": "reconcile.apply_publication",
        "late_result": "reconcile.engine.record_late_effect",
        "task_recovery": "reconcile.task_run_of",
        "observed_head": "observe_ci.collect.branch_head",
        "observed_ci": "observe_ci.collect.evaluate_snapshot",
        "command": "controller.authorize_followup",
        "table_command": "controller._apply_table_command",
        "task_selection": "controller._actionable",
    }

    def test_an_injected_error_in_any_step_never_stops_the_tick(self):
        """One contribution errors in one step, whatever its state: the tick
        returns, stages at most the pause of that contribution, and leaves it
        stopped in an admitted state."""
        pause = {"issue_number": 12,
                 "comment": {"id": 900, "body": "/upstreaming pause", "user": dict(OWNER)}}
        count = errored = 0
        for key, record in self.records():
            for step, target in self.INJECTIONS.items():
                pubs = (publication(record, "published"),)
                with self.subTest(record=key, step=step), \
                        mock.patch(target, side_effect=RuntimeError("injected failure")) as hit:
                    output = tick(record, pubs, observe=True, verdict="passed", comments=[pause])
                    count += 1
                    after = final(output, record)
                    self.assertIsNone(engine.state_problem(after))
                    if not hit.called:
                        self.assertEqual(output.failures, [])
                        continue
                    errored += 1
                    self.assertEqual(len(output.failures), 1)
                    self.assertEqual(len(output.report["controller"]["alerts"]), 1)
                    self.assertTrue(engine.stopped(after))
                    self.assertEqual(output.report["requested_effects"], [])
                    self.assertEqual(output.report["task_launches"], [])
                    if record["paused"] or record["phase"] in lifecycle.TERMINAL:
                        # Already stopped, or terminal: the verb does not apply.
                        self.assertEqual(output.staged, [])
                        continue
                    self.assertEqual([kind for kind, _r in output.staged],
                                     ["contributions", "events"])
                    self.assertEqual(events(output)[0]["kind"], "pause_on_processing_error")
                    self.assertEqual((after["paused_by"], after["active_task"],
                                      after["revision"]),
                                     ("controller", None, record["revision"]))
        self.assertGreater(count, 650)
        self.assertGreater(errored, 250)


if __name__ == "__main__":
    unittest.main()
