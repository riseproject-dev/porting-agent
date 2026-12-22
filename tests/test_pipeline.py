# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""End to end, locally: plan -> (agent) -> verified Result -> publish -> reconcile.

GitHub is replaced by a fake read-only API and local bare repositories; the
artifact listing of the run is hand-written. Nothing touches the network.
"""

import hashlib
import io
import json
import tempfile
import unittest
import urllib.parse
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from pipeline import lifecycle, observe_ci, schemas, tasks
from pipeline import tick as tick_module
from pipeline.steps import decide as controller
from scripts import artifact, fork_push, run_result
from tests import helpers
from tests.helpers import (
    NOW,
    awaiting_submission,
    commit_files,
    contribution,
    git,
    init_repo,
    policy,
)


def engine_state(record):
    return f"{record['phase']}.{record['activity']}"


class FakeApi:
    """Answers the GET paths pipeline/collect.py uses, from in-memory data."""

    def __init__(self, heads, runs=None, jobs=None):
        self.heads, self.runs, self.jobs = heads, runs or {}, jobs or {}

    def get(self, path):
        if "/branches/" in path:
            repo = path.split("/repos/")[1].split("/branches/")[0]
            h = self.heads.get(repo)
            if h is None:
                from pipeline.collect import CollectError
                raise CollectError("HTTP 404")
            return {"name": urllib.parse.unquote(path.rsplit("/branches/", 1)[1]), "commit": {"sha": h, "commit": {"tree": {"sha": "t" * 40}}, "parents": []}}
        if path.startswith("/repos/") and path.count("/") == 3:
            name = path[len("/repos/"):]
            return {"id": 2, "full_name": name, "default_branch": "main"}
        if "/issues/" in path and path.rsplit("/", 1)[1].isdigit():
            # The description read of the conversation ledger.
            return {}
        if "/pulls/" in path:
            number = int(path.rsplit("/", 1)[1])
            return {"number": number, "head": {"ref": "riscv64-dev", "repo": {"id": 2}},
                    "base": {"ref": "main"}}
        raise AssertionError(path)

    def paginate_all(self, path, **kwargs):
        if kwargs.get("report") is not None:
            kwargs["report"]["pages"] = 1
        return self.paginate(path)

    def paginate(self, path, key=None, max_pages=10):
        if "check-runs" in path:
            return [{"id": job["id"], "name": job["name"], "status": job["status"],
                     "conclusion": job.get("conclusion"), "app": {"slug": "github-actions"}}
                    for jobs in self.jobs.values() for job in jobs]
        if "/artifacts" in path:
            rid = int(path.split("/runs/")[1].split("/")[0])
            return [{"id": rid * 10, "name": "cp312-manylinux_riscv64-", "size_in_bytes": 10, "expired": False}] \
                if rid in self.jobs else []
        if "/actions/runs?" in path:
            sha = path.split("head_sha=")[1].split("&")[0]
            return [r for r in self.runs.get("all", []) if r["head_sha"] == sha]
        if "/jobs" in path:
            rid = int(path.split("/runs/")[1].split("/")[0])
            return self.jobs.get(rid, [])
        return []


class TestPipeline(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = self.root = Path(self.tmp.name)
        up = init_repo(root / "up")
        self.base = commit_files(up, {".github/workflows/wheels.yml": "on: [push]\njobs: {}\n"})
        for name in ("example/proj", "riseproject-upstreaming/proj"):
            bare = root / f"{name}.git"
            bare.parent.mkdir(parents=True, exist_ok=True)
            git(root, "init", "-q", "--bare", "-b", "main", str(bare))
            git(up, "push", "-q", str(bare), "HEAD:refs/heads/main", "HEAD:refs/heads/riscv64-dev")
        self.fork_bare = root / "riseproject-upstreaming/proj.git"
        self._saved = (fork_push.URL_TEMPLATE, list(fork_push.TEST_EXTRA_CONFIG))
        fork_push.URL_TEMPLATE = f"file://{root}/{{}}.git"
        fork_push.TEST_EXTRA_CONFIG[:] = ["-c", "protocol.file.allow=always"]
        self._api_request = fork_push.API_REQUEST
        from tests.helpers import FakeGitData
        self.git_data = fork_push.API_REQUEST = FakeGitData(root)
        self.rec = contribution(activity="fix_needed", last_ci_evidence_id=None)
        self.rec["upstream"]["base_sha"] = self.base
        self.rec["fork"]["head_sha"] = self.base
        self.now = datetime(2026, 11, 18, 12, tzinfo=timezone.utc)

    def tearDown(self):
        fork_push.URL_TEMPLATE, extra = self._saved
        fork_push.TEST_EXTRA_CONFIG[:] = extra
        fork_push.API_REQUEST = self._api_request
        self.tmp.cleanup()

    def fork_head(self):
        return git(self.fork_bare, "rev-parse", "refs/heads/riscv64-dev")

    def test_full_loop(self):
        """The worker reviews its patch in its own run and the run pushes its
        commits; the controller reads the head on the branch."""
        pol = policy(read_only=False)
        # 1. Controller selects a development patch; pipeline/tasks.py names its run.
        res = controller.tick(contributions={"c": self.rec}, consumed={}, policy=pol,
                              inputs=controller.Inputs(now=self.now))
        self.assertEqual(len(res.requested_effects), 1)
        # The committed request: the record the publish job and the
        # reconciler read holds the requested task.
        claimed = [r for k, r in res.staged if k == "contributions"][-1]
        self.assertEqual(claimed["active_task"]["dedupe_key"],
                         res.requested_effects[0]["dedupe_key"])
        self.assertEqual(claimed["budget"]["attempts_used"], 1)
        request = tasks.request_from_active(claimed)
        launch = tasks.launch(request)
        self.assertEqual((launch["workflow"], launch["task_id"]),
                         ("worker.lock.yml", claimed["active_task"]["dedupe_key"]))
        task = tasks.task_data(request, claimed, allowed_paths=[".github/workflows/*"])
        self.assertNotIn("review", task)
        self.assertEqual((task["fork_name"], task["fork_repository_id"]), ("proj", 2))

        # 2. The agent (simulated): patch in a clone, write the artifact files.
        agent = self.root / "agent"
        git(self.root, "clone", "-q", "-b", "riscv64-dev", str(self.fork_bare), str(agent))
        commit_files(agent, {".github/workflows/wheels.yml": "on: [push]\njobs: {riscv64: {runs-on: ubuntu-24.04-riscv}}\n"},
                     msg="BLD: build riscv64 wheels")
        mbox = git(agent, "format-patch", "--stdout", self.base).encode() + b"\n"
        committed = git(agent, "rev-parse", "HEAD")
        bundle = self.root / "series.bundle"
        git(agent, "bundle", "create", "-q", str(bundle), f"{self.base}..HEAD")
        proposal = {"schema_version": 1, "contribution_id": task["contribution_id"], "outcome": "patch",
                    "expected_revision": task["revision"], "expected_head": task["expected_head"],
                    "ref": task["ref"], "reconstruction_base": task["expected_head"],
                    "operation": "append", "head": committed,
                    "fork_repository_id": 2, "changed_files": [".github/workflows/wheels.yml"],
                    "patch_digest": hashlib.sha256(mbox).hexdigest(), "diagnosis": "add riscv64 row",
                    "progress": "requirement_fixed"}
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("porting-out/proposal.json", json.dumps(proposal))
            z.writestr("porting-out/patches.mbox", mbox)
            z.writestr("porting-out/series.bundle", bundle.read_bytes())
        zdata = buf.getvalue()
        digest = "sha256:" + hashlib.sha256(zdata).hexdigest()

        # 3. The safe outputs of the run uploaded the artifact: the trusted
        # job takes the one proposal artifact of its own run.
        art = run_result.select([{"id": 900, "name": "porting-out", "expired": False,
                                  "digest": digest, "workflow_run": {"id": 4242}}],
                                run_id="4242", run_attempt=1)
        run_result.check_bytes(zdata, art)
        out = self.root / "in"
        zpath = self.root / "p.zip"
        zpath.write_bytes(zdata)
        artifact.extract(zpath, out)

        # 4. The push job: prepare without a token, push with the lease on the
        # expected head, then the checks on the pushed commits.
        self.assertEqual((task["generation"], task["dedupe_key"]),
                         (0, claimed["active_task"]["dedupe_key"]))
        work = self.root / "push"
        prepared = fork_push.prepare(
            record=claimed, task=task, proposal=json.loads((out / "proposal.json").read_text()),
            bundle=out / "series.bundle", work=work,
            fork_lookup=lambda n: {"id": 2, "full_name": n, "archived": False},
            observe_head=self.fork_head)
        self.assertEqual((prepared["push"], prepared["fork_name"], prepared["workflows"]),
                         (True, "proj", True), prepared)
        outcome = fork_push.push(prepared, work=work, token=None)
        self.assertEqual(outcome["status"], "pushed", outcome)
        new_head = self.fork_head()
        # The commit on the branch is the worker's own, signed: the outcome
        # names it, and the delivered one is its series head.
        self.assertEqual((new_head, outcome["series_head"]), (outcome["head"], committed))
        self.assertIsNone(fork_push.signed_image_problem(work, start=self.base, image=new_head,
                                                         head=committed))
        with mock.patch("scripts.worker_gate.validate", return_value={"status": "accepted"}):
            outcome["check"] = fork_push.check(
                record=claimed, task=task, proposal=proposal, prepared=prepared, work=work,
                mbox=out / "patches.mbox", report=None, agent_log=None)
        self.assertEqual(outcome["check"]["status"], "accepted", outcome["check"])
        publishing = claimed

        # 5. Reconcile: fold the publication, observe the new head and its CI.
        rec = publishing
        runs = {"all": [{"id": 7, "head_sha": new_head, "run_attempt": 1, "status": "completed",
                         "conclusion": "success", "workflow_id": 1, "event": "pull_request",
                         "pull_requests": [{"number": 1}], "path": ".github/workflows/wheels.yml"}]}
        jobs = {7: [{"id": 70, "run_id": 7, "name": "build riscv64", "status": "completed",
                     "conclusion": "success", "started_at": "x", "labels": ["ubuntu-24.04-riscv"]}]}
        api = FakeApi({"riseproject-upstreaming/proj": new_head}, runs, jobs)
        snap = tick_module.Snapshot(contributions={"c": rec}, consumed={}, evidence={})
        pub = dict(outcome, artifact=art.__dict__, task=task, worker_run_id="4242",
                   publication_artifact_id=903,
                   changed_files=outcome["check"].pop("changed_files"))
        tick = tick_module.tick(api, snap, policy=pol, now=self.now, publications=[pub])
        kinds = [k for k, _ in tick.staged]
        final = [r for k, r in tick.staged if k == "contributions"][-1]
        self.assertEqual(final["fork"]["head_sha"], new_head)
        # head change = new work revision
        self.assertEqual(final["revision"], self.rec["revision"] + 1)
        self.assertEqual([e["kind"] for k, e in tick.staged if k == "events"],
                         ["record_pushed_patch", "record_head_change", "nominate_for_handoff"])
        self.assertTrue(final["last_ci_evidence_id"].startswith("ci-2-7-1"))
        self.assertIsNone(final["active_task"])
        self.assertEqual((final["phase"], final["activity"]), ("handoff", "awaiting_submission"))
        self.assertEqual(final["pending_human_action"]["kind"], "submit_upstream")
        self.assertEqual(final["handoff_request"]["head"], new_head)
        self.assertIn("evidence", kinds)
        # Passed CI on the new head: nothing more for an agent to do right now.
        self.assertEqual(tick.report["requested_effects"], [])

    def test_result_without_publication_does_not_enter_waiting_ci(self):
        # A blocked proposal is a delivered Result, but nothing is pushed.
        rec = dict(self.rec, activity="agent_running")
        api = FakeApi({"riseproject-upstreaming/proj": self.base})
        snap = tick_module.Snapshot(contributions={"c": rec}, consumed={}, evidence={})
        pub = {"status": "rejected", "reason": "nothing to publish (outcome blocked)", "operation": None,
               "artifact": None, "task": {"contribution_id": rec["contribution_id"], "revision": rec["revision"]}}
        tick = tick_module.tick(api, snap, policy=policy(), now=self.now, publications=[pub], observe=False)
        final = [r for k, r in tick.staged if k == "contributions"][-1]
        self.assertEqual(final["fork"]["head_sha"], self.base)
        self.assertNotEqual(final["activity"], "waiting_ci")


if __name__ == "__main__":
    unittest.main()


class TestPushResults(unittest.TestCase):
    def setUp(self):
        self.rec = contribution(activity="agent_running", active_task={
            "dedupe_key": "example--proj/12@g0.r0:development_patch", "task": "development_patch",
            "generation": 0, "revision": 0, "attempt": 1, "requested_at": NOW,
            "deadline_at": "2026-11-19T12:00:00+00:00", "launched_at": None,
            "reason_ids": [], "feedback_evidence_ids": []})
        self.now = datetime(2026, 11, 18, 12, tzinfo=timezone.utc)
        self.task = {"contribution_id": self.rec["contribution_id"], "revision": self.rec["revision"],
                     "generation": 0, "dedupe_key": self.rec["active_task"]["dedupe_key"]}

    def tick(self, rec, pubs, now=None):
        snap = tick_module.Snapshot(contributions={"c": rec}, consumed={}, evidence={})
        # The controller reads the branch for a pushed, failed or stale push:
        # here it is still at the head the task started from.
        with mock.patch("pipeline.tick.collect.branch_head",
                        return_value={"head": self.task.get("expected_head")}):
            return tick_module.tick(None, snap, policy=policy(read_only=False), now=now or self.now,
                                  publications=pubs,
                                  observe=False)

    def final(self, t):
        return [r for k, r in t.staged if k == "contributions"][-1]

    def test_a_failed_push_is_retried_as_a_fresh_task_then_waits_for_human(self):
        """A push that did not land leaves the task without a usable Result:
        a fresh graph within `failed_tasks`, never a retry of the same
        Result, then the human wait once that budget is spent."""
        limit = lifecycle.budget_limit("failed_tasks", policy())
        self.assertEqual(self.rec["budget"]["failed_tasks"], 0)
        pub = {"status": "push_failed", "failure_class": "infrastructure", "reason": "HTTP 502",
               "task": self.task, "worker_run_id": "4242", "publication_artifact_id": 1}
        t = self.tick(self.rec, [pub])
        rec = self.final(t)
        self.assertEqual([e["kind"] for k, e in t.staged if k == "events"],
                         ["allocate_task_retry"])
        self.assertEqual((rec["activity"], rec["active_task"]["attempt"],
                          rec["budget"]["failed_tasks"]), ("agent_running", 2, 1))
        self.assertNotIn("publication_retries", t.report)
        current, verbs = rec, []
        for artifact_id in range(2, 8):
            task = dict(self.task, revision=current["revision"],
                        dedupe_key=current["active_task"]["dedupe_key"])
            out = self.tick(current, [dict(pub, task=task, publication_artifact_id=artifact_id)])
            current = self.final(out)
            verbs += [e["kind"] for k, e in out.staged if k == "events"]
            if current["activity"] != "agent_running":
                break
        # Every failure but the one that reaches the limit got a fresh task.
        self.assertEqual(verbs, ["allocate_task_retry"] * (limit - 2) + ["exhaust_failed_tasks"])
        pending = current["pending_human_action"]
        self.assertEqual((current["activity"], pending["kind"], pending["counter"],
                          current["budget"]["failed_tasks"]),
                         ("waiting_human", "task_failed", "failed_tasks", limit))

    def test_validation_rejection_asks_agent_stale_does_not(self):
        rej = {"status": "rejected", "failure_class": "validation", "reason": "outside scope", "task": self.task,
               "worker_run_id": "1", "publication_artifact_id": 9}
        t = self.tick(self.rec, [rej])
        # The rejection makes it fix_needed and the same tick requests the
        # patch again: no failing CI job and no feedback is recorded, so
        # `request_patch` applies.
        self.assertEqual([e["task"] for e in t.report["requested_effects"]], ["development_patch"])
        self.assertEqual(self.final(t)["active_task"]["task"], "development_patch")
        self.assertEqual(self.final(t)["budget"]["failed_tasks"], 1)
        self.assertEqual(self.final(t)["revision"], self.rec["revision"] + 1)
        # Stale: `discard_stale_patch` returns to `development.fix_needed` at
        # a new revision without charging `failed_tasks`; the next task is
        # requested for the new revision.
        stale = dict(rej, failure_class="stale", publication_artifact_id=10)
        t = self.tick(self.rec, [stale])
        events = [e for k, e in t.staged if k == "events"]
        self.assertEqual([e["kind"] for e in events], ["discard_stale_patch", "request_patch"])
        self.assertEqual(events[0]["to"]["activity"], "fix_needed")
        self.assertEqual(self.final(t)["budget"]["failed_tasks"], 0)
        self.assertEqual(self.final(t)["revision"], self.rec["revision"] + 1)

    def test_late_no_change_cannot_regress_exact_head_handoff(self):
        rec = awaiting_submission(revision=self.rec["revision"])
        for status in ("no_change", "rejected", "published", "infra_error"):
            with self.subTest(status=status):
                pub = {"status": status, "task": self.task, "worker_run_id": "8",
                       "publication_artifact_id": 88, "operation": None, "artifact": None}
                t = self.tick(rec, [pub])
                final = self.final(t)
                # Only the replay fence changes: the Result is recorded, never folded.
                self.assertEqual(dict(final, processed_results=[]),
                                 dict(rec, processed_results=[]))
                self.assertIn(88, final["processed_results"])
                self.assertEqual(t.report["publications"][0]["ignored"],
                                 "late Result during handoff")
                events = [e for k, e in t.staged if k == "events"]
                self.assertEqual([e["kind"] for e in events], ["record_late_effect"])
                self.assertEqual(events[0]["from"], {})
                self.assertEqual(events[0]["details"]["result_status"], status)
                self.assertEqual(t.report["requested_effects"], [])

    def test_verified_review_paths_are_persisted_in_contribution_scope(self):
        self.rec["scope_paths"] = ["build.yml"]
        op = {"operation_id": "op-1", "proposed": {"changed_files": ["build.yml", "test.yml"]}}
        updated, _ = tick_module.apply_publication(
            self.rec, {"status": "published", "operation": op, "candidate": "b" * 40,
                       "branch_head": "b" * 40}, now=self.now.isoformat())
        self.assertEqual(updated["scope_paths"], ["build.yml", "test.yml"])


class TestTaskPayloadBudget(unittest.TestCase):
    def test_large_plan_is_projected_without_losing_worker_contract(self):
        paths = [".github/workflows/wheels.yml", ".github/workflows/test.yml"]
        evidence = {"evidence_id": "plan-c-r10", "kind": "plan",
                    "summary": "summary " * 1000, "limitations": ["limit " * 500],
                    "data": {"proposal": {"decision": "develop",
                                            "admission_class": "configuration_integration",
                                            "allowed_paths": paths,
                                            "architecture_precedent": "native " * 2000,
                                            "risks": "risk " * 2000,
                                            "path_coverage": [
                                                {"area": "build", "paths": [paths[0]],
                                                 "assessment": "build details " * 1000},
                                                {"area": "test", "paths": [paths[1]],
                                                 "assessment": "test details " * 1000}]},
                             "dependency_graph": {"assessment": "dependency " * 3000},
                             "research": {"upstream_issues": {"findings": "x" * 100000}}}}
        item = tasks._reason_item(evidence)
        encoded = json.dumps(item, separators=(",", ":"), ensure_ascii=False).encode()
        self.assertLess(len(encoded), 8000)
        self.assertEqual(item["evidence_id"], "plan-c-r10")
        self.assertEqual(item["data"]["proposal"]["allowed_paths"], paths)
        self.assertEqual([row["area"] for row in item["data"]["proposal"]["path_coverage"]],
                         ["build", "test"])
        self.assertIn("dependency", item["data"]["dependency_graph"]["assessment"])
        self.assertNotIn("research", item["data"])

    def test_complete_plan_reference_is_digest_bound_and_names_no_commit(self):
        """The task file names the plan by path and SHA-256 of the committed
        file; the commit is the one of the reference to the task file, which
        the resolver adds (with the URL)."""
        from pipeline import task_build
        evidence = {"plan-c-r10": {"evidence_id": "plan-c-r10", "kind": "plan",
                                   "data": {"full": "research"}}}
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            path = root / ".state/evidence/plan-c-r10.json"
            path.parent.mkdir(parents=True)
            path.write_text('{"kind":"plan","evidence_id":"plan-c-r10","data":{"full":"research"}}\n')
            reference = task_build._reference(
                "plan-c-r10", task_build.file_digest_reader(root, evidence))
            self.assertEqual(reference["sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
        self.assertEqual(reference["path"], ".state/evidence/plan-c-r10.json")
        self.assertEqual(set(reference), {"path", "sha256"})
        # A plan not committed yet is digested as the store writes it.
        staged = task_build.file_digest_reader(None, evidence)("plan-c-r10")
        self.assertEqual(staged, hashlib.sha256(task_build.file_bytes(
            evidence["plan-c-r10"])).hexdigest())

    def test_feedback_projection_preserves_response_ids_and_exact_paths(self):
        evidence = {"evidence_id": "review-1", "kind": "human_relay", "summary": "s" * 9000,
                    "limitations": [], "data": {"reviews": [], "review_ids": [],
                    "comments": [{"id": 42, "body": "change " * 3000, "path": "test.yml",
                                  "line": 7, "url": "https://example.test/comment"}],
                    "comment_ids": [42], "conversation_comments": [],
                    "conversation_comment_ids": []}}
        item = tasks._reason_item(evidence)
        self.assertEqual(item["data"]["comment_ids"], [42])
        self.assertEqual(item["data"]["comments"][0]["path"], "test.yml")
        self.assertEqual(item["data"]["comments"][0]["line"], 7)
        self.assertLessEqual(len(item["data"]["comments"][0]["body"]), 1200)


class TestTaskRunRecovery(unittest.TestCase):
    """A requested task is launched once its task file is committed, waited
    for while its run is in flight, and retried within `failed_tasks` when
    its run never starts or ends without a usable Result, then handed to a
    human."""

    def setUp(self):
        self.now = datetime(2026, 11, 18, 20, tzinfo=timezone.utc)
        self.rec = contribution(phase="planning", activity="agent_running", revision=1)
        self.rec["active_task"] = {"dedupe_key": "example--proj/12@1:planning", "task": "planning",
                                   "revision": 1, "requested_at": "2026-11-18T19:22:14+00:00",
                                   "deadline_at": "2026-11-19T01:22:14+00:00",
                                   "launched_at": "2026-11-18T19:22:14+00:00", "generation": 0,
                                   "attempt": 1, "reason_ids": [], "feedback_evidence_ids": []}
        self.key = self.rec["active_task"]["dedupe_key"]

    def tick(self, runs, readings=None, rec=None, now=None, observe=False):
        rec = rec or self.rec
        snap = tick_module.Snapshot(contributions={"c": rec}, consumed={},
                                  evidence=helpers.committed_history(rec)
                                  if rec.get("active_task") else {})
        api = helpers.NoReadApi() if observe else None
        with mock.patch.object(observe_ci, "observe", return_value=observe_ci.Observation()):
            return tick_module.tick(api, snap, policy=policy(read_only=False),
                                  now=now or self.now, publications=[], observe=observe,
                                  task_runs=runs, run_readings=readings or {})

    def run_of(self, key, run_id="1", status="completed"):
        return {"id": run_id, "workflow": "planner.lock.yml", "name": key, "status": status,
                "conclusion": "success" if status == "completed" else None,
                "created_at": "2026-11-18T19:23:00Z", "updated_at": "2026-11-18T19:40:00Z"}

    def missing(self, key, run_id="1"):
        return {key: {"result": {"run_id": run_id, "status": "completed",
                                 "conclusion": "success", "ended_at": "2026-11-18T19:40:00Z",
                                 "publication": False}, "failure": None}}

    def final(self, t):
        recs = [r for k, r in t.staged if k == "contributions"]
        return recs[-1] if recs else self.rec

    def test_a_run_without_a_result_is_retried_then_waits_for_a_human(self):
        rec, key = self.rec, self.key
        for attempt, run_id in ((2, "1"), (3, "2")):
            t = self.tick([self.run_of(key, run_id)], self.missing(key, run_id), rec=rec)
            rec = self.final(t)
            self.assertEqual((rec["activity"], rec["active_task"]["attempt"]),
                             ("agent_running", attempt))
            self.assertIsNone(rec["active_task"]["launched_at"])
            self.assertNotEqual(rec["active_task"]["dedupe_key"], key)
            key = rec["active_task"]["dedupe_key"]
            rec = dict(rec, active_task=dict(rec["active_task"],
                                             launched_at="2026-11-18T19:30:00+00:00"))
        t = self.tick([self.run_of(key, "3")], self.missing(key, "3"), rec=rec)
        rec = self.final(t)
        self.assertEqual((rec["activity"], rec["active_task"], rec["pending_human_action"]["kind"]),
                         ("waiting_human", None, "task_failed"))

    def test_a_run_in_flight_is_left_alone(self):
        t = self.tick([self.run_of(self.key, status="in_progress")])
        self.assertEqual([r for k, r in t.staged if k == "events"], [])
        self.assertIn("waiting for run 1", t.report["task_recovery"][0]["decision"])

    def test_a_run_that_never_shows_up_is_retried_after_the_start_bound(self):
        early = datetime(2026, 11, 18, 19, 40, tzinfo=timezone.utc)
        self.assertEqual(self.tick([], now=early).staged, [])
        rec = self.final(self.tick([]))
        self.assertEqual((rec["revision"], rec["active_task"]["attempt"]), (2, 2))
        for kind, staged in self.tick([]).staged:
            schemas.validate({"contributions": "contribution", "events": "event"}.get(kind, kind),
                             staged)

    def test_handoff_clears_obsolete_active_task_without_launch(self):
        rec = awaiting_submission(revision=self.rec["revision"], active_task=self.rec["active_task"])
        t = self.tick([self.run_of(self.key)], self.missing(self.key), rec=rec)
        self.assertEqual(t.report["task_launches"], [])
        self.assertIsNone(self.final(t)["active_task"])

    def test_the_run_listing_unknown_decides_and_launches_nothing(self):
        t = self.tick(None)
        self.assertEqual(t.staged, [])
        self.assertEqual(t.report["task_launches"], [])

    def test_an_observing_tick_launches_a_committed_task_once(self):
        rec = dict(self.rec, active_task=dict(self.rec["active_task"], launched_at=None))
        t = self.tick([], rec=rec, observe=True)
        self.assertEqual(t.report["task_launches"], [tasks.launch(tasks.request_from_active(rec))])
        launched = self.final(t)
        self.assertEqual(launched["active_task"]["launched_at"], self.now.isoformat())
        again = self.tick([], rec=launched, observe=True)
        self.assertEqual(again.report["task_launches"], [])

    def test_launch_replays_committed_request_with_workflow_per_task(self):
        req = tasks.request_from_active(self.rec)
        launch = tasks.launch(req)
        self.assertEqual((launch["workflow"], launch["task_id"]), ("planner.lock.yml", self.key))
        self.assertEqual(launch, tasks.launch(tasks.request_from_active(self.rec)))
        dev = dict(self.rec, phase="development", active_task=dict(self.rec["active_task"], task="development_patch"))
        self.assertEqual(tasks.launch(tasks.request_from_active(dev))["workflow"],
                         "worker.lock.yml")
        self.assertIsNone(tasks.request_from_active(dict(self.rec, paused=True)))
        self.assertIsNone(tasks.request_from_active(dict(self.rec, revision=2)))
