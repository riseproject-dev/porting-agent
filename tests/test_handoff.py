# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The submission of the live closeio--ciso8601/1 record.

`/upstreaming submit-upstream` on the live record at the gate runs the whole
handoff by the table: the submission rewrite task (review loop included) and its trusted check, the
build of the upstream branch `riscv64` from the reviewed series, CI on its
clean head, the submission package, and the locked wait for the upstream PR
with its three exits. Development stays on `riscv64-dev`, which nothing here
writes, and the development PR is never closed. The controller makes the two
remote effects of the handoff itself, in the effects pass of its own run
(``effects.run``), and folds their outcomes in the tick. The fake GitHub
below answers the reads of the controller, records every call, and holds
the resources the effects change.
"""

import base64
import contextlib
import copy
import hashlib
import io
import json
import os
import re
import tempfile
import unittest
import urllib.error
import urllib.parse
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from pipeline import (
    app_token,
    collect,
    commands,
    effects,
    engine,
    handoff,
    lifecycle,
    status_ledger,
)
from pipeline import (
    tick as tick_module,
)
from pipeline.common import CONTROL_REPO
from pipeline.steps import decide as controller
from scripts import ci_rerun, submission
from tests import helpers
from tests.helpers import OWNER, STRANGER, description, policy, refusal, steering_list, take
from tests.test_live_submission_gate import (
    CI_EVIDENCE,
    CID,
    FIXTURES,
    FORK,
    HEAD,
    SUBMIT,
    comment,
    gate_record,
    load,
)

PLAN = "plan-closeio--ciso8601--1-r2"
BASE = "cbe05770dc95966a9bf0bff32bbcfa8ba0a3cbf8"
UPSTREAM_ID = 20633992
FORK_PATH = "/repos/riseproject-upstreaming/ciso8601"
APP = {"id": 41898282, "login": "riseproject-dev[bot]", "type": "Bot"}
T0 = "2026-11-23T09:00:00+00:00"
# The reviewed series: the live series has no debug commit, so the reviewed
# commit has the tree of the candidate head and another message, hence
# another head.
TREE = "7" * 40
CLEAN = "c1" * 20
REVIEWED_MESSAGE = ("Build riscv64 wheels on Linux\n\nAdd a native riscv64 row to the wheel "
                    "build matrix.")
TITLE = "Build riscv64 wheels on Linux"
BODY = ("## Summary\n\nAdd a native riscv64 row to the wheel build matrix.\n\n## Testing\n\n"
        "- [x] CI on the fork")
# Where a record stands in the submission: `handoff.preparing` and the step
# that is due there (``World.state``), the rewrite step with or without its
# requested task.
PREPARING = "handoff.preparing"
REWRITE_DUE = f"{PREPARING}:rewrite"
REWRITE_STATE = f"{PREPARING}:rewrite:task"
BUILD_STATE = f"{PREPARING}:upstream_branch"
CI_STATE = f"{PREPARING}:tests"
PACKAGE_STATE = f"{PREPARING}:package"
RUN_ID = 45008094068


def at(minutes: int, day: str = "2026-11-23") -> datetime:
    return datetime.fromisoformat(f"{day}T09:00:00+00:00") + timedelta(minutes=minutes)


class FakeGitHub:
    """The resources the handoff reads and changes, and every call made."""

    def __init__(self):
        self.branches = {"riscv64-dev": HEAD, "riscv64": None}
        self.trees = {HEAD: TREE, CLEAN: TREE}
        self.messages = {CLEAN: REVIEWED_MESSAGE}
        self.compare = json.loads((FIXTURES / "fork-compare.json").read_text())
        self.dev_pr = {"id": 5437693983, "number": 1, "state": "open", "merged": False}
        self.comments: dict[int, dict] = {}
        self.upstream: list[dict] = []
        self.closed: list[dict] = []
        # The pull requests of the fork that are open from `riscv64`.
        self.fork_prs: list[dict] = []
        self.ci_state = "success"
        # Other jobs of the run, as (name, conclusion), the attempt of the
        # run, and the annotations of each job by its id.
        self.ci_extra_jobs: list[tuple[str, str]] = []
        self.ci_attempt = 1
        self.annotations: dict[int, list[dict]] = {}
        self.ci_heads: list[str] = []
        self.calls: list[tuple[str, str]] = []
        self.fail_post = False
        # The HTTP status a rerun request is refused with, when set.
        self.rerun_error: int | None = None
        # What the push of `riscv64` does instead of writing the branch:
        # an exception to raise, or ``"lost"`` (the push is accepted and the
        # branch reads back as it was).
        self.push_failure: BaseException | str | None = None
        # What the build reports for CI on a clean head of another tree.
        self.ci_dispatch = {"ci_dispatch": handoff.DISPATCHED,
                            "ci_workflow": ".github/workflows/lint.yml", "ci_run_id": 31}

    # Reads of the controller (collect.Api.get).
    def get(self, path: str):
        self.calls.append(("GET", path))
        if path.startswith("/repos/closeio/ciso8601/pulls?state=closed&"):
            return copy.deepcopy(self.closed)
        if path.startswith(f"/repos/{CONTROL_REPO}/issues/comments/"):
            return copy.deepcopy(self.comments[int(path.rsplit("/", 1)[1])])
        for pr in self.upstream:
            if path == f"/repos/closeio/ciso8601/pulls/{pr['number']}":
                return copy.deepcopy(pr)
        if path == f"/repos/{FORK['name']}/actions/runs/{RUN_ID}" and self.ci_heads:
            return {"id": RUN_ID, "head_sha": self.ci_heads[-1],
                    "run_attempt": self.ci_attempt, "status": "completed"}
        if path == f"/repos/{FORK['name']}":
            return {"id": FORK["repository_id"], "full_name": FORK["name"],
                    "default_branch": "master", "fork": True,
                    "parent": {"full_name": "closeio/ciso8601", "id": UPSTREAM_ID}}
        if description(path) is not None:
            # The description read of the conversation ledger.
            return description(path)
        raise collect.CollectError(f"GET {path}: HTTP 404")

    def paginate_all(self, path, **kwargs):
        if kwargs.get("report") is not None:
            kwargs["report"]["pages"] = 1
        return self.paginate(path)

    def paginate(self, path: str, *, key=None, max_pages=10, **_kwargs):
        # The steering lists of a task the controller allocates: no human text.
        found = steering_list(path)
        if found is not None:
            return found
        self.calls.append(("GET", path))
        match = re.fullmatch(rf"/repos/{FORK['name']}/check-runs/([0-9]+)/annotations\?per_page=100",
                             path)
        if match:
            return copy.deepcopy(self.annotations.get(int(match.group(1)), []))
        raise collect.CollectError(f"GET {path}: HTTP 404")

    def mutate(self, method: str, path: str):
        """The rerun request of the fork token: a new attempt."""
        self.calls.append((method, path))
        if self.rerun_error:
            raise urllib.error.HTTPError(path, self.rerun_error, "refused", None, None)
        self.ci_attempt += 1

    def branch_head(self, _api, full_name, ref):
        self.calls.append(("GET", f"/repos/{full_name}/branches/{ref}"))
        head = self.branches.get(ref)
        if head is None:
            return None
        return {"head": head, "tree": self.trees.get(head, "t" * 40), "parents": [BASE]}

    def compare_commits(self, _api, full_name, base, head):
        self.calls.append(("GET", f"/repos/{full_name}/compare/{base}...{head}"))
        if head == HEAD:
            return copy.deepcopy(self.compare)
        if head in self.messages:
            # The clean series as GitHub signed it: the reviewed tree and
            # message, verified.
            return dict(copy.deepcopy(self.compare), commits=[
                {"sha": head, "commit": {"message": self.messages[head],
                                         "tree": {"sha": self.trees.get(head, TREE)},
                                         "verification": {"verified": True}}}])
        raise collect.CollectError("unknown head")

    def upstream_pull_requests(self, _api, record, ref="riscv64"):
        self.calls.append(("GET", f"/repos/{record['upstream']['full_name']}/pulls?state=open&"
                                  f"head=riseproject-upstreaming:{ref}&per_page=100"))
        return [handoff.normalize_pull(pr) for pr in self.upstream]

    def fork_pull_requests(self, _api, fork, ref="riscv64"):
        self.calls.append(("GET", f"/repos/{fork['name']}/pulls?state=open&"
                                  f"head=riseproject-upstreaming:{ref}&per_page=100"))
        return copy.deepcopy(self.fork_prs)

    def ci_snapshot(self, _api, full_name, head, **_kw):
        self.calls.append(("GET", f"/repos/{full_name}/actions/runs?head_sha={head}"))
        self.ci_heads.append(head)
        run = {"id": RUN_ID, "head_sha": head, "run_attempt": self.ci_attempt,
               "status": "completed", "conclusion": self.ci_state, "workflow_id": 426522359,
               "event": "pull_request", "path": ".github/workflows/lint.yml"}
        jobs = [{"id": job_id, "run_id": run["id"], "name": name, "status": "completed",
                 "conclusion": conclusion, "started_at": "x", "labels": ["ubuntu-24.04-riscv"]}
                for job_id, (name, conclusion) in enumerate(
                    [("Build - ubuntu-24.04-riscv (riscv64)", self.ci_state),
                     *self.ci_extra_jobs], start=1)]
        return collect.CiSnapshot(repository={"id": FORK["repository_id"], "full_name": FORK["name"]},
                                  head_sha=head, runs=[run], jobs_by_run={run["id"]: jobs},
                                  artifacts_by_run={})

    # The reads and the one write of the issue token.
    def request(self, method, path, body=None):
        self.calls.append((method, path.split("?", 1)[0]))
        if method == "GET" and path.startswith(f"/repos/{CONTROL_REPO}/issues/1/comments"):
            return [copy.deepcopy(c) for c in self.comments.values()]
        if method == "POST" and path == f"/repos/{CONTROL_REPO}/issues/1/comments":
            if self.fail_post:
                raise status_ledger.LedgerError("ledger API HTTP 502")
            cid = 9000 + len(self.comments)
            self.comments[cid] = {
                "id": cid, "body": body["body"], "user": dict(APP),
                "html_url": f"https://github.com/{CONTROL_REPO}/issues/1#issuecomment-{cid}",
                "issue_url": f"https://api.github.com/repos/{CONTROL_REPO}/issues/1"}
            return copy.deepcopy(self.comments[cid])
        if method == "GET" and path.startswith(f"/repos/{CONTROL_REPO}/issues/comments/"):
            return copy.deepcopy(self.comments[int(path.rsplit("/", 1)[1])])
        raise AssertionError(f"unexpected {method} {path}")

    def fork_writes(self):
        """Every write to a fork branch: the build of `riscv64`."""
        return [c for c in self.calls if c[0] == "PUSH"]

    def writes(self):
        return [c for c in self.calls if c[0] != "GET"]


class World:
    """The live record under the controller: each tick is one controller run,
    the effects pass on the committed record first (``effects.run``), then
    the tick that folds its outcome."""

    def __init__(self, record=None, p=None):
        self.record = record or gate_record()
        self.evidence = {CI_EVIDENCE: load("evidence-ci.json"), PLAN: load("plan.json")}
        self.consumed: dict[int, dict] = {}
        self.events: list[dict] = []
        self.gh = FakeGitHub()
        self.policy = p or policy()
        self.reports: list[dict] = []
        self.publication = 9100
        # Every fork token the effects pass minted, as (permissions,
        # repositories), and a mint that fails when set.
        self.minted: list[tuple[dict, list[str]]] = []
        self.mint_error: BaseException | None = None
        # Whether the run has the issue token of the package comment.
        self.issue_token = True

    def audited(self):
        keys = {(e.get("details") or {}).get("observation_key") for e in self.events
                if e["kind"] == "record_audit_observation"}
        return {CID: {k for k in keys if k}}

    def mint(self, permissions, repositories):
        if self.mint_error is not None:
            raise self.mint_error
        self.minted.append((dict(permissions), list(repositories)))
        return "fork-token"

    def build(self, record, evidence, *, read_api, mint, wait=None, **_kwargs):
        """``handoff.build_upstream_branch`` without git: the same reads, the
        same order, and the same refusals, on the fake fork. The build with
        git is the subject of ``TestUpstreamBranchWithGit``."""
        gh = self.gh
        plan = handoff.upstream_branch_plan(record, evidence)
        head = plan["commit"]
        blocked = handoff.upstream_branch_blocked(read_api, record)
        if blocked:
            raise handoff.HandoffBlocked(blocked)
        observed = (collect.branch_head(read_api, plan["fork"], "riscv64") or {}).get("head")
        if observed != head:
            open_prs = collect.upstream_pull_requests(read_api, record, "riscv64")
            if open_prs:
                raise handoff.HandoffBlocked("an upstream PR is open from riscv64: "
                                             + ", ".join(f"#{p['number']}" for p in open_prs))
            mint()
            gh.calls.append(("PUSH", f"riscv64:{observed or ''}->{head}"))
            if isinstance(gh.push_failure, BaseException):
                raise gh.push_failure
            if gh.push_failure != "lost":
                gh.branches["riscv64"] = head
        after = collect.branch_head(read_api, plan["fork"], "riscv64")
        if not after or after["head"] != head:
            raise handoff.HandoffError("the ref readback does not show the reviewed head")
        ci = {"ci_dispatch": handoff.NOT_NEEDED}
        if plan["review"].get("clean_tree") != plan["review"].get("candidate_tree"):
            ci = dict(gh.ci_dispatch)
            if ci["ci_dispatch"] == handoff.DISPATCHED:
                mint()
                gh.calls.append(("POST", f"/repos/{plan['fork']}/actions/workflows/lint.yml"
                                         "/dispatches"))
        return {"clean_head": head, "series_head": head, "replaced": observed,
                "written": observed != head, **ci}

    def patched(self):
        """The reads of the collector answered by the fake GitHub."""
        gh = self.gh
        stack = contextlib_stack(
            mock.patch("pipeline.collect.branch_head", gh.branch_head),
            mock.patch("pipeline.collect.compare_commits", gh.compare_commits),
            mock.patch("pipeline.collect.ci_snapshot", gh.ci_snapshot),
            mock.patch("pipeline.collect.upstream_pull_requests", gh.upstream_pull_requests),
            mock.patch("pipeline.collect.fork_pull_requests", gh.fork_pull_requests),
            mock.patch("pipeline.collect.development_review_feedback", return_value=None),
            mock.patch("pipeline.collect.upstream_review_feedback", return_value=None),
            mock.patch("pipeline.handoff.build_upstream_branch", self.build),
            mock.patch.object(ci_rerun.Api, "mutate", lambda _api, method, path: gh.mutate(
                method, path)))
        return stack

    def effects(self, now: datetime) -> dict[str, dict]:
        """The effects pass of one controller run on the committed record."""
        with self.patched():
            return effects.run(self.gh, [copy.deepcopy(self.record)], dict(self.evidence),
                               self.policy, self.mint, now=now,
                               issue_api=self.gh if self.issue_token else None,
                               sleep=lambda _s: None)

    def tick(self, now: datetime, *, comments=(), publications=(), outcomes=None):
        """One controller run. ``outcomes`` replaces the outcomes of the
        effects pass (``{}``: the run made no effect)."""
        if outcomes is None:
            outcomes = self.effects(now)
        self.outcomes = outcomes
        snap = tick_module.Snapshot({"c": self.record}, dict(self.consumed),
                                  dict(self.evidence), self.audited())
        with self.patched():
            out = tick_module.tick(self.gh, snap, policy=self.policy, now=now,
                                 publications=list(publications), comments=list(comments),
                                 effect_outcomes=outcomes, task_runs=[])
        self.assertion_free(out)
        for kind, rec in out.staged:
            if kind == "contributions":
                self.record = rec
            elif kind == "events":
                self.events.append(dict(rec, sequence=len(self.events) + 24))
            elif kind == "evidence":
                self.evidence[rec["evidence_id"]] = rec
            elif kind == "commands":
                self.consumed[rec["comment_id"]] = rec
        self.reports.append(out.report)
        return out

    @staticmethod
    def assertion_free(out):
        if out.failures:
            raise out.failures[0].error

    def kinds(self, out):
        return [e["kind"] for k, e in out.staged if k == "events"]

    @property
    def state(self):
        """The state of the record and, in `handoff.preparing`, the step that
        is due (and whether the rewrite task is requested)."""
        key = engine.state_key(self.record)
        if key != PREPARING:
            return key
        step = lifecycle.submission_step(self.record)
        held = step == lifecycle.STEP_REWRITE and self.record.get("active_task")
        return f"{key}:{step}" + (":task" if held else "")

    @property
    def calls(self):
        """The failed calls counted for the record (`budget.github_failures`)."""
        return int(self.record["budget"]["github_failures"]["count"])

    def outcome(self, effect, status, **values):
        """An outcome of the effects pass for the record as it is, as
        ``effects._outcome`` shapes it."""
        return {CID: effects._outcome(self.record, effect, status, **values)}

    def rewrite_outcome(self, verdict="pass", reasons=(), expires_at=None, **over):
        """The trusted outcome of the requested rewrite task, as the worker's
        publish job writes it and the controller collects it."""
        work = self.record["active_task"]
        self.publication += 1
        out = {"status": submission.REWRITE, "stage": "submission_check", "approved_head": HEAD,
               "base_sha": BASE, "verdict": verdict, "reasons": list(reasons),
               "task": {"task": "submission_rewrite", "contribution_id": CID,
                        "revision": work["revision"], "generation": work["generation"],
                        "dedupe_key": work["dedupe_key"], "expected_head": HEAD},
               "worker_run_id": str(self.publication * 10), "publication_artifact_id": self.publication}
        if expires_at is not None:
            out["publication_artifact_expires_at"] = expires_at
        if verdict == submission.PASS:
            out.update(title=TITLE, body=BODY, head=CLEAN, clean_tree=TREE, candidate_tree=TREE,
                       commits=[{"message": REVIEWED_MESSAGE, "tree": TREE}],
                       series_digest="5" * 64, text_digest=submission.text_digest(TITLE, BODY),
                       rules_from=[], review_loop_rounds=2)
        out.update(over)
        return out


def contextlib_stack(*managers):
    import contextlib

    stack = contextlib.ExitStack()
    for manager in managers:
        stack.enter_context(manager)
    return stack


def failed_call(world: World, reason="HandoffError: HTTP 502") -> dict:
    """The outcome of a pass in which a call of the effect of the record's
    state failed."""
    return world.outcome(effects.handoff_effect(world.record), effects.FAILED, reason=reason)


def submitted(world: World | None = None) -> World:
    """The live record once `submit-upstream` is accepted: the review task is
    requested in the same tick."""
    world = world or World()
    world.tick(at(0), comments=[comment(SUBMIT)])
    return world


def rewritten(world: World | None = None) -> World:
    """The live record once its rewrite (reviewed in the worker's own loop)
    passed the trusted check: the next controller run builds `riscv64`."""
    world = submitted(world)
    world.tick(at(1), publications=[world.rewrite_outcome()])
    return world


def reviewed(world: World | None = None) -> World:
    """The same as ``rewritten``: the review is part of the rewrite task."""
    return rewritten(world)


def other_tree(world: World | None = None) -> World:
    """The live record whose rewritten series has another tree than the
    candidate head: CI must run on the clean head of `riscv64`."""
    world = submitted(world)
    world.tick(at(1), publications=[world.rewrite_outcome(clean_tree="9" * 40, commits=[
        {"message": REVIEWED_MESSAGE, "tree": "9" * 40}])])
    world.gh.trees[CLEAN] = "9" * 40
    return world


def through(target: str) -> World:
    """The live record taken along the success path up to ``target``."""
    world = reviewed()
    minute = 2
    while world.state != target:
        world.tick(at(minute))
        minute += 1
        if minute > 10:
            raise AssertionError(f"stuck in {world.state}")
    return world


def upstream_pr(**over):
    pr = {"id": 777, "number": 205, "state": "open", "merged_at": None,
          "html_url": "https://github.com/closeio/ciso8601/pull/205",
          "base": {"ref": "master", "repo": {"id": UPSTREAM_ID}},
          "head": {"ref": "riscv64", "sha": CLEAN, "repo": {"id": FORK["repository_id"]}},
          "user": {"id": OWNER["id"], "login": OWNER["login"], "type": "User"}}
    for key, value in over.items():
        if isinstance(value, dict) and isinstance(pr.get(key), dict):
            pr[key] = dict(pr[key], **value)
        else:
            pr[key] = value
    return pr


class TestLivePath(unittest.TestCase):
    def test_submit_to_the_upstream_pr_wait_and_verification(self):
        world = World()
        self.assertEqual(world.record["fork"]["head_ref"], "riscv64-dev")
        out = world.tick(at(0), comments=[comment(SUBMIT)])
        self.assertEqual(world.kinds(out), ["submit_upstream", "request_submission_rewrite"])
        self.assertEqual(world.state, REWRITE_STATE)
        approval = world.record["handoff_approval"]
        self.assertEqual((approval["head"], approval["revision"], approval["actor"]),
                         (HEAD, 6, {"id": OWNER["id"], "login": OWNER["login"]}))
        self.assertEqual(approval["evidence_ids"], [CI_EVIDENCE, PLAN])
        # The rewrite task is uncredentialed and writes nothing; no effect is
        # made and nothing remote yet.
        [work] = out.report["requested_effects"]
        self.assertEqual((work["task"], work["expected_head"]),
                         ("submission_rewrite", HEAD))
        self.assertEqual(world.record["active_task"]["reason_ids"], [PLAN, CI_EVIDENCE])
        self.assertEqual((out.report["effects"], world.outcomes, world.minted), ([], {}, []))

        # The checked rewrite, reviewed in the worker's own loop: the record
        # waits for the build of `riscv64`, with no revision bump. The run
        # that accepts it made its effects pass before, on a record that had
        # no effect due.
        out = world.tick(at(1), publications=[world.rewrite_outcome()])
        self.assertEqual(world.kinds(out), ["accept_submission_rewrite"])
        self.assertEqual((world.state, world.record["revision"]), (BUILD_STATE, 6))
        rewrite = world.evidence[world.record["submission_rewrite_id"]]
        self.assertEqual((rewrite["kind"], rewrite["data"]["head"], rewrite["data"]["title"]),
                         ("submission_rewrite", CLEAN, TITLE))
        self.assertEqual((world.outcomes, world.gh.fork_writes()), ({}, []))
        plan = handoff.upstream_branch_plan(world.record, world.evidence)
        self.assertEqual({k: plan[k] for k in ("fork", "base_sha", "approved", "commit", "tree",
                                               "digest", "run_id", "artifact_id")},
                         {"fork": FORK["name"], "base_sha": BASE, "approved": HEAD,
                          "commit": CLEAN, "tree": TREE, "digest": "5" * 64,
                          "run_id": str(rewrite["data"]["artifact"]["run_id"]),
                          "artifact_id": rewrite["data"]["artifact"]["artifact_id"]})
        self.assertEqual(effects.due(world.record, world.policy, at(2), evidence=world.evidence),
                         effects.UPSTREAM_BRANCH)

        # The next run builds `riscv64` in its effects pass, under a lease
        # that it does not exist yet, with one token of the one fork, and the
        # tick takes the row of the read-back.
        out = world.tick(at(2))
        self.assertEqual(world.outcomes[CID], {
            "effect": "upstream_branch", "status": "confirmed", "contribution_id": CID,
            "revision": 6, "state": PREPARING, "clean_head": CLEAN, "series_head": CLEAN, "written": True,
            "ci_dispatch": {"head_sha": CLEAN, "dispatched": False, "workflow": None,
                            "run_id": None,
                            "reason": "not_needed: the clean head has the tree of the candidate "
                                      "head"}})
        self.assertEqual(world.minted, [(effects.FORK_PERMISSIONS, ["ciso8601"])])
        self.assertEqual(world.kinds(out), ["confirm_clean_head"])
        self.assertEqual(out.report["effects"], [
            {"contribution": CID, "effect": "upstream_branch", "status": "confirmed",
             "folded": True, "verb": "confirm_clean_head"}])
        confirmed = next(e for e in world.events if e["kind"] == "confirm_clean_head")
        self.assertEqual((confirmed["cause"]["id"], confirmed["details"]["head"],
                          confirmed["details"]["written"]),
                         (f"upstream-branch-{CLEAN}", CLEAN, True))
        self.assertEqual(world.gh.branches, {"riscv64-dev": HEAD, "riscv64": CLEAN})
        self.assertEqual(world.gh.fork_writes(), [("PUSH", f"riscv64:->{CLEAN}")])
        self.assertEqual((world.record["clean_head_sha"], world.record["fork"]["head_sha"]),
                         (CLEAN, HEAD))
        self.assertEqual(world.record["clean_head_ci_since"], at(2).isoformat())
        self.assertEqual(world.record["clean_head_ci_dispatch"],
                         world.outcomes[CID]["ci_dispatch"])
        # CI on the clean head: the evidence of the candidate head, which has
        # the same tree, is accepted.
        self.assertEqual(world.state, CI_STATE)
        out = world.tick(at(3))
        self.assertEqual(world.kinds(out), ["accept_clean_head_ci"])
        self.assertEqual(world.record["last_ci_evidence_id"], CI_EVIDENCE)
        self.assertEqual(world.gh.ci_heads[-1], HEAD)
        self.assertEqual(world.state, PACKAGE_STATE)
        self.assertEqual(world.gh.comments, {})

        # The next run posts the package with the issue token, reads it
        # back, and the tick takes the row of the read-back.
        out = world.tick(at(4))
        [posted] = world.gh.comments.values()
        self.assertEqual(world.outcomes[CID], {
            "effect": "submission_package", "status": "confirmed", "contribution_id": CID,
            "revision": 6, "state": PREPARING, "comment_id": posted["id"],
            "comment_url": posted["html_url"], "existing": False})
        self.assertEqual(world.kinds(out), ["confirm_submission_package"])
        self.assertEqual(world.state, "handoff.waiting_upstream_pr")
        self.assertEqual(world.record["pending_human_action"]["kind"], "open_upstream_pr")
        self.assertEqual(world.record["handoff_request"],
                         {"command_id": f"package-comment-{posted['id']}", "head": CLEAN,
                          "revision": 6, "comment_url": posted["html_url"]})
        self.assertNotIn("active_operation_id", world.record)
        self.assertEqual(posted["body"], handoff.build_package(
            world.record, plan=load("plan.json"), ci=world.evidence[CI_EVIDENCE],
            review=world.evidence[world.record["submission_rewrite_id"]],
            commits=[{"sha": CLEAN, "message": REVIEWED_MESSAGE}],
            files=[".github/workflows/build-wheels.yml", "pyproject.toml"])["comment"])
        self.assertIn("riseproject-upstreaming:riscv64?quick_pull=1", posted["body"])
        self.assertIn("development PR [`riseproject-upstreaming/ciso8601#2`]"
                      "(https://github.com/riseproject-upstreaming/ciso8601/pull/2), which stays open",
                      posted["body"])
        self.assertEqual((world.record["revision"], world.record["fork"], world.record["generation"]),
                         (6, FORK, 0))
        entry = status_ledger.render(world.events[-1], world.record, "https://run")
        self.assertIn(posted["html_url"], entry)
        self.assertIn(f"/upstreaming retract-pr revision=6 head={CLEAN}", entry)
        # The package needed no fork token: the one mint was the push.
        self.assertEqual(len(world.minted), 1)

        # The human opens the PR from `riscv64`; observation verifies it.
        world.gh.upstream = [upstream_pr()]
        out = world.tick(at(5))
        self.assertEqual(world.kinds(out), ["verify_upstream_pr"])
        self.assertEqual(world.state, "upstream_review.waiting_ci_or_review")
        self.assertEqual((world.record["upstream_pr"]["head_ref"],
                          world.record["upstream_pr"]["head_sha"]), ("riscv64", CLEAN))
        self.assertIsNone(world.record["pending_human_action"])
        # Upstream review works on `riscv64` at the head of the upstream PR:
        # observing it there is no head change and bumps no revision.
        revision = world.record["revision"]
        self.assertEqual(lifecycle.recorded_head(world.record), CLEAN)
        # The recorded head of upstream review is the upstream PR's; the fork
        # keeps the approved head of `riscv64-dev`.
        self.assertEqual(world.record["fork"]["head_sha"], HEAD)
        out = world.tick(at(6))
        self.assertNotIn("head_changed", world.kinds(out))
        self.assertNotIn("record_head_change", world.kinds(out))
        self.assertEqual(world.record["revision"], revision)
        self.assertEqual(world.record["upstream_pr"]["head_sha"], CLEAN)
        # `riscv64-dev` and the development PR were never touched; the only
        # writes were `riscv64` and the tracking issue.
        self.assertEqual(world.gh.branches["riscv64-dev"], HEAD)
        self.assertEqual(world.gh.dev_pr["state"], "open")
        self.assertEqual(world.gh.writes(), [("PUSH", f"riscv64:->{CLEAN}"),
                                             ("POST", f"/repos/{CONTROL_REPO}/issues/1/comments")])
        self.assertEqual(len(world.minted), 1)

    def test_a_failed_rewrite_returns_to_development_with_its_reasons(self):
        for step, verb, revision in (("rewrite", "reject_submission_rewrite", 7),):
            with self.subTest(step=step):
                world = submitted()
                reasons = [f"{step}: CONTRIBUTING.md asks for a CHANGELOG entry the series lacks"]
                outcome = world.rewrite_outcome("fail", reasons)
                out = world.tick(at(2), publications=[outcome])
                # The next development task is requested in the same tick and
                # carries the reasons as its feedback.
                self.assertEqual(world.kinds(out), [verb, "request_patch"])
                rejected = next(r for k, r in out.staged if k == "events" and r["kind"] == verb)
                self.assertEqual((rejected["to"]["phase"], rejected["to"]["activity"],
                                  rejected["to"]["revision"]),
                                 ("development", "fix_needed", revision))
                [eid] = world.record["pending_feedback_evidence_ids"]
                self.assertEqual(world.evidence[eid]["data"]["reasons"], reasons)
                self.assertIn(reasons[0], world.evidence[eid]["summary"])
                for name in ("clean_head_sha", "submission_rewrite_id",
                             "handoff_request", "pending_human_action"):
                    self.assertIsNone(world.record[name], name)
                self.assertEqual(world.record["active_task"]["task"], "development_repair")
                self.assertEqual(world.record["active_task"]["feedback_evidence_ids"], [eid])
                self.assertIn(eid, world.record["active_task"]["reason_ids"])
                # Nothing was posted and no branch was written.
                self.assertEqual((world.gh.comments, world.gh.fork_writes(), world.minted),
                                 ({}, [], []))
                self.assertEqual(world.gh.branches["riscv64"], None)
                # The ledger entry renders no untrusted reason.
                entry = status_ledger.render(rejected, world.record, "https://run")
                self.assertNotIn("CHANGELOG", entry)

    def test_a_pass_of_a_check_that_read_no_review_loop_is_relaunched_free(self):
        """A rewrite Result checked before the deploy was never reviewed: it
        is not accepted, and a task without a usable Result of the earlier
        pipeline is relaunched with nothing charged."""
        world = submitted()
        before = copy.deepcopy(world.record)
        outcome = world.rewrite_outcome()
        outcome.pop("review_loop_rounds")
        out = world.tick(at(1), publications=[outcome])
        self.assertEqual(world.kinds(out), ["reallocate_after_pipeline_failure"])
        self.assertEqual(world.state, REWRITE_STATE)
        self.assertIsNone(world.record["submission_rewrite_id"])
        self.assertEqual(world.record["budget"], before["budget"])
        self.assertNotEqual(world.record["active_task"]["dedupe_key"],
                            before["active_task"]["dedupe_key"])
        # The stamped pass is accepted.
        world = submitted()
        self.assertEqual(world.kinds(world.tick(at(1), publications=[world.rewrite_outcome()])),
                         ["accept_submission_rewrite"])

    def test_a_split_the_project_requires_fails_the_rewrite_and_returns_to_development(self):
        """The rewrite may squash and reword; a split into trees the approved
        series never has fails its check, so the split commits are made and
        approved in development."""
        world = submitted()
        reasons = ["commit 2: its tree is not a tree of the approved series (a split)"]
        out = world.tick(at(2), publications=[world.rewrite_outcome("fail", reasons)])
        self.assertEqual(world.kinds(out)[0], "reject_submission_rewrite")
        self.assertEqual(world.state, "development.agent_running")
        [eid] = world.record["pending_feedback_evidence_ids"]
        self.assertEqual(world.evidence[eid]["data"]["reasons"], reasons)
        self.assertEqual(world.gh.branches["riscv64"], None)

    def test_an_unusable_rewrite_is_a_work_retry(self):
        for step, state in (("rewrite", REWRITE_STATE),):
            with self.subTest(step=step):
                world = submitted()
                world.record["budget"]["failed_tasks"] = 0
                limit = lifecycle.budget_limit("failed_tasks", world.policy)
                make = world.rewrite_outcome
                first = world.record["active_task"]["dedupe_key"]
                unusable = ({"status": "rejected", "failure_class": "validation",
                             "reason": "the review is malformed"},
                            {"verdict": "pass", "commits": []})
                # Every failure but the one that reaches the limit gets a
                # fresh task, and each is counted in `failed_tasks`.
                for failed in range(1, limit):
                    out = world.tick(at(2), publications=[make(**unusable[failed % 2])])
                    self.assertEqual(world.kinds(out), ["allocate_task_retry"])
                    self.assertEqual(world.state, state)
                    self.assertEqual(world.record["budget"]["failed_tasks"], failed)
                    self.assertNotEqual(world.record["active_task"]["dedupe_key"], first)
                    first = world.record["active_task"]["dedupe_key"]
                # Once `failed_tasks` is spent, a human resumes a fresh rewrite.
                out = world.tick(at(3), publications=[make(verdict="maybe")])
                self.assertEqual(world.kinds(out), ["exhaust_failed_tasks"])
                pending = world.record["pending_human_action"]
                self.assertEqual((world.state, pending["kind"], pending["counter"]),
                                 ("handoff.waiting_human", "task_failed", "failed_tasks"))
                self.assertEqual(world.record["budget"]["failed_tasks"], limit)
                revision = world.record["revision"]
                out = world.tick(at(4), comments=[comment(
                    f'/upstreaming resume revision={revision} reason="x"', cid=940)])
                self.assertEqual(world.kinds(out),
                                 ["resume_handoff", "request_submission_rewrite"])
                self.assertEqual((world.state, world.record["budget"]["failed_tasks"]),
                                 (REWRITE_STATE, 0))

    def test_an_unreviewed_rewrite_is_relaunched_free_a_bounded_number_of_times(self):
        """No reviewer ran on the rewrite: the failure is the pipeline's, so
        nothing is charged (`failed_tasks` stays), until its free relaunches
        are spent."""
        world = submitted()
        make = world.rewrite_outcome
        budget = dict(world.record["budget"])
        for used in range(3):
            first = world.record["active_task"]["dedupe_key"]
            out = world.tick(at(2), publications=[make(status="unreviewed", failure_class=None,
                                                       reason="no reviewer ran")])
            self.assertEqual(world.kinds(out), ["reallocate_after_pipeline_failure"])
            self.assertEqual(world.state, REWRITE_STATE)
            self.assertEqual(world.record["budget"], budget)
            self.assertNotEqual(world.record["active_task"]["dedupe_key"], first)
            self.assertEqual(world.record["active_task"]["review_free"], used + 1)
        out = world.tick(at(3), publications=[make(status="unreviewed", failure_class=None,
                                                   reason="no reviewer ran")])
        self.assertEqual(world.kinds(out), ["allocate_task_retry"])

    def test_a_review_of_another_revision_or_state_is_late(self):
        world = submitted()
        late = world.rewrite_outcome()
        late["task"]["revision"] = 5
        out = world.tick(at(1), publications=[late])
        self.assertEqual(world.kinds(out), ["record_late_effect"])
        self.assertEqual(world.state, REWRITE_STATE)
        world = through(PACKAGE_STATE)
        out = world.tick(at(20), outcomes={},
                         publications=[dict(late, task=dict(late["task"], revision=7),
                                            publication_artifact_id=1)])
        self.assertEqual(world.kinds(out), ["record_late_effect"])

    def test_a_run_that_made_no_effect_takes_no_row_and_counts_nothing(self):
        """A controller run that makes no effects pass (an untrusted run, a
        read-only policy) leaves the record waiting: only an outcome moves it
        or is counted."""
        for target in (BUILD_STATE, PACKAGE_STATE):
            with self.subTest(state=target):
                world = through(target)
                before = copy.deepcopy(world.record)
                for minute in (20, 26, 200):
                    out = world.tick(at(minute), outcomes={})
                    self.assertEqual((world.kinds(out), out.report["effects"]), ([], []))
                self.assertEqual(world.record, before)
                self.assertEqual(world.calls, 0)

    def test_a_read_only_policy_or_a_pause_makes_no_effect(self):
        for target, effect in ((BUILD_STATE, effects.UPSTREAM_BRANCH),
                               (PACKAGE_STATE, effects.SUBMISSION_PACKAGE)):
            with self.subTest(state=target):
                world = through(target)
                writes = world.gh.writes()
                due = lambda record, p, **kw: effects.due(  # noqa: E731
                    record, p, at(20), evidence=world.evidence, **kw)
                self.assertEqual(due(world.record, world.policy), effect)
                self.assertIsNone(due(world.record, policy(read_only=True)))
                self.assertIsNone(due(dict(world.record, paused=True), world.policy))
                self.assertIsNone(due(dict(world.record, handoff_approval=None), world.policy))
                spent = copy.deepcopy(world.record)
                spent["budget"]["github_failures"] = dict(
                    lifecycle.fresh_github_failures(),
                    count=lifecycle.budget_limit("github_failures", world.policy))
                self.assertIsNone(due(spent, world.policy))
                world.policy = policy(read_only=True)
                self.assertEqual(world.effects(at(20)), {})
                world.policy = policy()
                world.record = dict(world.record, paused=True)
                self.assertEqual(world.effects(at(20)), {})
                self.assertEqual((world.gh.writes(), world.minted[1:]), (writes, []))
        # Without the issue token of the run, no package is posted.
        world = through(PACKAGE_STATE)
        world.issue_token = False
        self.assertIsNone(effects.due(world.record, world.policy, at(20), package=False))
        out = world.tick(at(20))
        self.assertEqual((world.outcomes, world.kinds(out), world.gh.comments), ({}, [], {}))

    def test_an_outcome_of_another_revision_or_state_is_not_folded(self):
        """An outcome is folded only for the state and the revision the pass
        read, on a record that is not paused: anything else takes no row, is
        counted nowhere, and the next pass reads again."""
        world = reviewed()
        good = world.outcome(effects.UPSTREAM_BRANCH, effects.CONFIRMED, clean_head=CLEAN,
                             written=True, ci_dispatch=handoff.ci_dispatch_record(
                                 world.record, {"clean_head": CLEAN,
                                                "ci_dispatch": handoff.NOT_NEEDED}))[CID]
        before = copy.deepcopy(world.record)
        for name, outcome in {
                "another revision": dict(good, revision=5),
                "another state": dict(good, state="handoff.waiting_upstream_pr"),
                "a failed call of another revision": dict(
                    good, status=effects.FAILED, revision=7, reason="HTTP 502"),
                "a return of another state": dict(good, status=effects.REPAIR,
                                                  state="handoff.waiting_human"),
                "another contribution": dict(good, contribution_id="example--proj/12")}.items():
            with self.subTest(outcome=name):
                cid = outcome["contribution_id"]
                out = world.tick(at(2), outcomes={cid: outcome})
                self.assertEqual(world.kinds(out), [])
                self.assertEqual(world.record, before)
                if cid == CID:
                    self.assertEqual(out.report["effects"], [
                        {"contribution": CID, "effect": "upstream_branch",
                         "status": outcome["status"], "folded": False,
                         **({"reason": outcome["reason"]} if "reason" in outcome else {})}])
                else:
                    self.assertEqual(out.report["effects"], [])
        # The outcome of the package takes no row of the build's state.
        out = world.tick(at(2), outcomes=world.outcome(
            effects.SUBMISSION_PACKAGE, effects.CONFIRMED, comment_id=1, comment_url="u",
            existing=False))
        self.assertEqual((world.kinds(out), out.report["effects"][0]["folded"]), ([], False))
        self.assertEqual(world.record, before)
        out = world.tick(at(2), outcomes={CID: good})
        self.assertEqual(world.kinds(out), ["confirm_clean_head"])

    def test_a_pause_in_the_same_run_keeps_the_outcome_unfolded_and_the_branch_is_adopted(self):
        """The pass built `riscv64` and a human paused in the same run: no
        row is taken for the outcome. After the resume, the pass reads the
        branch at the reviewed head and records it: nothing is written a
        second time and no token is minted."""
        world = reviewed()
        out = world.tick(at(2), comments=[comment('/upstreaming pause reason="hold"', cid=980)])
        self.assertEqual(world.kinds(out), ["pause"])
        self.assertEqual((world.outcomes[CID]["status"], world.outcomes[CID]["written"]),
                         (effects.CONFIRMED, True))
        self.assertEqual(out.report["effects"][0]["folded"], False)
        self.assertEqual((world.state, world.record["clean_head_sha"]), (BUILD_STATE, None))
        self.assertEqual((world.gh.branches["riscv64"], len(world.minted)), (CLEAN, 1))
        # While paused no pass makes an effect.
        out = world.tick(at(3))
        self.assertEqual((world.outcomes, world.kinds(out)), ({}, []))
        revision = world.record["revision"]
        out = world.tick(at(4), comments=[comment(
            f'/upstreaming resume revision={revision} reason="back"', cid=981)])
        self.assertEqual(world.kinds(out), ["resume_pause"])
        out = world.tick(at(5))
        self.assertEqual((world.outcomes[CID]["status"], world.outcomes[CID]["written"],
                          world.outcomes[CID]["revision"]),
                         (effects.CONFIRMED, False, revision + 1))
        self.assertEqual(world.kinds(out), ["confirm_clean_head"])
        self.assertFalse(world.events[-1]["details"]["written"])
        self.assertEqual((world.gh.fork_writes(), len(world.minted)),
                         ([("PUSH", f"riscv64:->{CLEAN}")], 1))


class TestRewriteExpiry(unittest.TestCase):
    """The rewritten series lives in the rewrite run's publication artifact,
    kept 30 days: an expired one leads back to a fresh rewrite, never to an
    endless wait."""

    @staticmethod
    def age(world, days):
        eid = world.record["submission_rewrite_id"]
        evidence = world.evidence[eid]
        stamp = datetime.fromisoformat(evidence["collected_at"]) - timedelta(days=days)
        world.evidence[eid] = dict(evidence, collected_at=stamp.isoformat())

    def test_the_expiry_follows_the_retention_the_worker_lock_uses(self):
        """The generated lock keeps the publication artifact for the
        repository variable's days when it is set; the controller's
        workflow hands that value to the tick."""
        world = rewritten()
        for value, fresh, stale in (("10", 8.9, 9), ("1", 0.4, 0.5), ("90", 88.9, 89),
                                    (None, 28.9, 29), ("0", 28.9, 29), ("x", 28.9, 29),
                                    ("401", 28.9, 29)):
            with self.subTest(value=value), mock.patch.dict(
                    "os.environ", {} if value is None else {handoff.RETENTION_ENV: value}):
                if value is None:
                    os.environ.pop(handoff.RETENTION_ENV, None)
                for days, expired in ((fresh, False), (stale, True)):
                    copy_ = dict(world.evidence)
                    eid = world.record["submission_rewrite_id"]
                    stamp = datetime.fromisoformat(copy_[eid]["collected_at"]) \
                        - timedelta(days=days)
                    copy_[eid] = dict(copy_[eid], collected_at=stamp.isoformat())
                    self.assertEqual(handoff.rewrite_expired(
                        world.record, copy_, datetime.fromisoformat(
                            world.evidence[eid]["collected_at"])), expired, days)

    @staticmethod
    def expiring(world, expires_at):
        eid = world.record["submission_rewrite_id"]
        evidence = copy.deepcopy(world.evidence)
        data = evidence[eid]["data"]
        data["artifact"] = dict(data["artifact"], expires_at=expires_at)
        return evidence, datetime.fromisoformat(evidence[eid]["collected_at"])

    def test_the_expiry_is_the_earliest_of_the_reported_expiry_and_the_retention(self):
        world = rewritten()
        eid = world.record["submission_rewrite_id"]
        collected = datetime.fromisoformat(world.evidence[eid]["collected_at"])
        with mock.patch.dict("os.environ", {}):
            os.environ.pop(handoff.RETENTION_ENV, None)
            for reported_days, days, expired in ((7, 5.9, False), (7, 6, True),
                                                 (90, 28.9, False), (90, 29, True)):
                with self.subTest(reported=reported_days, days=days):
                    evidence, _ = self.expiring(
                        world, (collected + timedelta(days=reported_days)).isoformat())
                    self.assertEqual(handoff.rewrite_expired(
                        world.record, evidence, collected + timedelta(days=days)), expired)
            # A Z suffix is read, and an invalid expiry is ignored.
            evidence, _ = self.expiring(world, (collected + timedelta(days=7)).strftime(
                "%Y-%m-%dT%H:%M:%SZ"))
            self.assertTrue(handoff.rewrite_expired(world.record, evidence,
                                                    collected + timedelta(days=6)))
            for invalid in ("soon", "", None, 12):
                with self.subTest(invalid=invalid):
                    evidence, _ = self.expiring(world, invalid)
                    self.assertFalse(handoff.rewrite_expired(
                        world.record, evidence, collected + timedelta(days=28.9)))
                    self.assertTrue(handoff.rewrite_expired(
                        world.record, evidence, collected + timedelta(days=29)))
            # A rewrite recorded without a reported expiry keeps the age rule.
            self.assertFalse(handoff.rewrite_expired(world.record, world.evidence,
                                                     collected + timedelta(days=28.9)))
            # A record that names no collected rewrite has nothing to expire.
            self.assertFalse(handoff.rewrite_expired(
                dict(world.record, submission_rewrite_id=None), world.evidence,
                collected + timedelta(days=400)))

    def test_the_rewrite_evidence_records_the_reported_expiry(self):
        world = submitted()
        world.tick(at(1), publications=[world.rewrite_outcome(
            expires_at="2026-12-20T09:00:00Z")])
        data = world.evidence[world.record["submission_rewrite_id"]]["data"]
        self.assertEqual(data["artifact"]["expires_at"], "2026-12-20T09:00:00Z")
        world = submitted()
        world.tick(at(1), publications=[world.rewrite_outcome()])
        data = world.evidence[world.record["submission_rewrite_id"]]["data"]
        self.assertIsNone(data["artifact"]["expires_at"])

    def test_a_reported_expiry_leads_back_to_a_fresh_rewrite(self):
        world = rewritten()
        eid = world.record["submission_rewrite_id"]
        collected = datetime.fromisoformat(world.evidence[eid]["collected_at"])
        world.evidence, _ = self.expiring(world, (collected + timedelta(days=2)).isoformat())
        self.assertFalse(handoff.rewrite_expired(world.record, world.evidence, at(2)))
        late = collected + timedelta(days=1.1)
        self.assertTrue(handoff.rewrite_expired(world.record, world.evidence, late))
        out = world.tick(late)
        self.assertEqual(world.kinds(out), ["expire_submission_rewrite", "request_submission_rewrite"])
        self.assertEqual(world.state, REWRITE_STATE)

    def test_an_expired_rewrite_is_never_built(self):
        world = rewritten()
        self.age(world, 28)
        self.assertFalse(handoff.rewrite_expired(world.record, world.evidence, at(2)))
        self.assertEqual(effects.due(world.record, world.policy, at(2), evidence=world.evidence),
                         effects.UPSTREAM_BRANCH)
        self.age(world, 1)
        self.assertTrue(handoff.rewrite_expired(world.record, world.evidence, at(2)))
        # The pass makes no effect for it: nothing is read, minted or pushed.
        self.assertIsNone(effects.due(world.record, world.policy, at(2), evidence=world.evidence))
        calls = len(world.gh.calls)
        self.assertEqual(world.effects(at(2)), {})
        self.assertEqual((len(world.gh.calls), world.minted), (calls, []))
        out = world.tick(at(2))
        self.assertEqual(world.kinds(out), ["expire_submission_rewrite", "request_submission_rewrite"])
        self.assertEqual((world.state, world.record["submission_rewrite_id"]),
                         (REWRITE_STATE, None))
        self.assertEqual((world.gh.fork_writes(), world.minted), ([], []))
        expired = next(e for e in world.events if e["kind"] == "expire_submission_rewrite")
        self.assertTrue(expired["cause"]["id"].startswith("expired-"))

    def test_an_expired_rewrite_is_not_built_by_an_outcome_of_the_same_run(self):
        """The expiry is decided before the count of failed calls: a failed
        call on an expired rewrite still leads back to a fresh rewrite."""
        world = rewritten()
        outcome = failed_call(world)
        self.age(world, 29)
        out = world.tick(at(2), outcomes=outcome)
        self.assertEqual(world.kinds(out), ["expire_submission_rewrite", "request_submission_rewrite"])
        self.assertEqual(world.state, REWRITE_STATE)

    def test_a_long_human_wait_before_the_build_leads_to_a_fresh_rewrite(self):
        world = reviewed()
        world.gh.fork_prs = [{"number": 1}]
        out = world.tick(at(2))
        self.assertEqual(world.kinds(out), ["require_branch_intervention"])
        self.assertEqual(world.state, "handoff.waiting_human")
        self.age(world, 40)
        world.gh.fork_prs = []
        out = world.tick(at(3), comments=[comment(
            f'/upstreaming resume revision={world.record["revision"]} reason="closed"', cid=990)])
        # The fresh rewrite is requested in the same tick.
        self.assertEqual(world.kinds(out), ["resume_handoff", "expire_submission_rewrite",
                                            "request_submission_rewrite"])
        self.assertEqual(world.state, REWRITE_STATE)
        self.assertIsNone(world.record["submission_rewrite_id"])
        self.assertEqual((world.gh.fork_writes(), world.minted), ([], []))


class TestFailedCalls(unittest.TestCase):
    """Each effect of the handoff: a pass in which a call failed takes no row
    and is counted in `github_failures`, the exhaustion names the budget in a
    human wait, and the resume starts that budget again."""

    CASES = ((BUILD_STATE, effects.UPSTREAM_BRANCH, "upstream_branch_failed",
              "exhaust_github_failures", "resume_handoff"),
             (PACKAGE_STATE, effects.SUBMISSION_PACKAGE, "submission_comment_failed",
              "exhaust_github_failures", "resume_handoff"))

    @staticmethod
    def fail(world, state, failing=True):
        """Make the call of the effect of ``state`` fail on the fake GitHub."""
        if state == BUILD_STATE:
            world.gh.push_failure = handoff.HandoffError("the lease write failed: HTTP 502") \
                if failing else None
        else:
            world.gh.fail_post = failing

    def test_failure_count_exhaustion_and_resume(self):
        limit = lifecycle.budget_limit("github_failures", policy())
        for state, effect, pending, exhaust, resume in self.CASES:
            with self.subTest(effect=effect):
                world = through(state)
                self.fail(world, state)
                revision = world.record["revision"]
                minute = 20
                for failures in range(1, limit + 1):
                    before = copy.deepcopy(world.record)
                    out = world.tick(at(minute))
                    minute += 1
                    outcome = world.outcomes[CID]
                    self.assertEqual((outcome["effect"], outcome["status"], outcome["state"],
                                      outcome["revision"]),
                                     (effect, effects.FAILED, PREPARING, revision))
                    self.assertTrue(outcome["reason"].startswith("HandoffError: "),
                                    outcome["reason"])
                    self.assertEqual(out.report["effects"], [
                        {"contribution": CID, "effect": effect, "status": "failed",
                         "reason": outcome["reason"], "github_failures": failures, "folded": True}])
                    self.assertEqual(world.calls, failures)
                    if failures < limit:
                        # No row: the count is the only change of the record.
                        self.assertEqual(world.kinds(out), [])
                        self.assertEqual(world.state, state)
                        self.assertEqual(
                            {k: v for k, v in world.record.items()
                             if k not in ("budget", "updated_at")},
                            {k: v for k, v in before.items()
                             if k not in ("budget", "updated_at")})
                        counted = world.record["budget"]["github_failures"]
                        self.assertEqual(world.record["budget"],
                                         dict(before["budget"], github_failures=counted))
                        # A failed call, not a failed read of the upstream.
                        self.assertEqual((counted["count"], counted["reads"],
                                          counted["repository"]), (failures, 0, 0))
                        self.assertIsNotNone(counted["since"])
                    else:
                        self.assertEqual(world.kinds(out), [exhaust])
                self.assertEqual(world.state, "handoff.waiting_human")
                self.assertEqual((world.record["pending_human_action"]["kind"],
                                  world.record["pending_human_action"]["counter"]),
                                 (pending, "github_failures"))
                self.assertEqual((world.events[-1]["details"]["github_failures"],
                                  world.events[-1]["details"]["pending_human_action"]),
                                 (limit, pending))
                self.assertIn({"contribution": CID,
                               "alert": f"github_failures is spent without a read-back: {exhaust}"},
                              out.report["controller"]["alerts"])
                # In the human wait no pass makes the effect.
                attempts = len([c for c in world.gh.writes()])
                out = world.tick(at(minute + 10))
                self.assertEqual((world.outcomes, world.kinds(out)), ({}, []))
                self.assertEqual(len(world.gh.writes()), attempts)
                self.fail(world, state, failing=False)
                revision = world.record["revision"]
                out = world.tick(at(minute + 11), comments=[comment(
                    f'/upstreaming resume revision={revision} reason="fixed"', cid=950)])
                self.assertEqual(world.kinds(out), [resume])
                self.assertEqual(world.events[-1]["details"]["restarted"],
                                 {"counter": "github_failures", "count": limit})
                self.assertEqual((world.state, world.record["revision"], world.calls),
                                 (state, revision + 1, 0))
                out = world.tick(at(minute + 12))
                self.assertEqual(world.outcomes[CID]["status"], effects.CONFIRMED)
                self.assertNotEqual(world.state, state)

    def test_a_success_after_failed_calls_takes_the_row(self):
        for state, effect, _pending, _exhaust, _resume in self.CASES:
            with self.subTest(effect=effect):
                world = through(state)
                self.fail(world, state)
                world.tick(at(20))
                world.tick(at(21))
                self.assertEqual((world.state, world.calls), (state, 2))
                self.fail(world, state, failing=False)
                out = world.tick(at(22))
                self.assertIn(world.kinds(out)[0], ("confirm_clean_head",
                                                    "confirm_submission_package"))
                self.assertNotEqual(world.state, state)

    def test_a_push_that_is_not_read_back_is_a_failed_call(self):
        """The row is taken only on a matching read-back: a push that
        `riscv64` does not show afterwards confirms nothing."""
        world = reviewed()
        world.gh.push_failure = "lost"
        out = world.tick(at(2))
        self.assertEqual((world.outcomes[CID]["status"], world.outcomes[CID]["reason"]),
                         (effects.FAILED, "HandoffError: the ref readback does not show the "
                                          "reviewed head"))
        self.assertEqual((world.kinds(out), world.state, world.calls), ([], BUILD_STATE, 1))
        self.assertIsNone(world.record["clean_head_sha"])

    def test_a_record_that_does_not_hold_what_the_effect_needs_is_counted(self):
        """No accepted rewrite of the approved head: nothing is attempted,
        and the pass is counted like a failed call, so the record ends in
        the human wait and never in a silent loop."""
        world = reviewed()
        world.evidence[world.record["submission_rewrite_id"]]["data"]["verdict"] = "fail"
        out = world.tick(at(2))
        outcome = world.outcomes[CID]
        self.assertEqual((outcome["status"], outcome["effect"]),
                         (effects.STALE, effects.UPSTREAM_BRANCH))
        self.assertIn("no accepted submission rewrite", outcome["reason"])
        self.assertEqual((world.kinds(out), world.calls), ([], 1))
        self.assertEqual((world.gh.fork_writes(), world.minted), ([], []))
        world.tick(at(3))
        out = world.tick(at(4))
        self.assertEqual(world.kinds(out), ["exhaust_github_failures"])

    def test_a_token_that_cannot_be_minted_is_a_failed_call(self):
        """A failed mint is a failed call of this contribution: counted,
        no row, nothing written, and no other token in its place."""
        world = reviewed()
        world.mint_error = app_token.MintError("App token API HTTP 401")
        with contextlib.redirect_stderr(io.StringIO()):
            out = world.tick(at(2))
        self.assertEqual((world.outcomes[CID]["status"], world.outcomes[CID]["reason"]),
                         (effects.FAILED, "MintError: App token API HTTP 401"))
        self.assertEqual((world.kinds(out), world.state, world.calls), ([], BUILD_STATE, 1))
        self.assertEqual((world.gh.fork_writes(), world.minted), ([], []))
        # The next run mints again and builds.
        world.mint_error = None
        out = world.tick(at(3))
        self.assertEqual(world.kinds(out), ["confirm_clean_head"])
        self.assertEqual(len(world.minted), 1)

    def test_a_build_that_cannot_be_admitted_returns_to_development(self):
        world = reviewed()
        world.gh.push_failure = handoff.HandoffInvalid("the lease on riscv64 conflicts: stale info")
        out = world.tick(at(2))
        self.assertEqual((world.outcomes[CID]["status"], world.outcomes[CID]["reason"]),
                         (effects.REPAIR, "the lease on riscv64 conflicts: stale info"))
        self.assertEqual(world.kinds(out), ["return_for_repair", "request_patch"])
        self.assertEqual((world.state, world.record["revision"]), ("development.agent_running", 7))
        for name in ("clean_head_sha", "handoff_request", "pending_human_action"):
            self.assertIsNone(world.record[name], name)
        returned = next(e for e in world.events if e["kind"] == "return_for_repair")
        self.assertEqual((returned["cause"]["id"], returned["details"]["reason"]),
                         ("upstream-branch-r6", "the lease on riscv64 conflicts: stale info"))
        self.assertEqual(world.gh.branches["riscv64"], None)
        self.assertEqual(world.calls, 0)

    def test_an_open_upstream_pr_from_riscv64_waits_for_a_human(self):
        world = reviewed()
        world.gh.upstream = [upstream_pr(head={"sha": "e" * 40})]
        out = world.tick(at(2))
        self.assertEqual((world.outcomes[CID]["status"], world.outcomes[CID]["reason"]),
                         (effects.BLOCKED, "an upstream PR is open from riscv64: #205"))
        self.assertEqual(world.kinds(out), ["require_branch_intervention"])
        self.assertEqual((world.state, world.record["pending_human_action"]["kind"]),
                         ("handoff.waiting_human", "upstream_branch_blocked"))
        self.assertIsNone(world.record["pending_human_action"]["counter"])
        self.assertEqual(world.events[-1]["details"]["reason"],
                         "an upstream PR is open from riscv64: #205")
        # Nothing was written, no token was minted, and nothing is counted.
        self.assertEqual((world.gh.fork_writes(), world.minted, world.calls), ([], [], 0))
        # Closed by a human; the resume builds `riscv64`.
        world.gh.upstream = []
        revision = world.record["revision"]
        out = world.tick(at(3), comments=[comment(
            f'/upstreaming resume revision={revision} reason="closed"', cid=951)])
        self.assertEqual(world.kinds(out), ["resume_handoff"])
        out = world.tick(at(4))
        self.assertEqual(world.kinds(out)[0], "confirm_clean_head")

    def test_a_pull_request_of_the_fork_from_riscv64_waits_for_a_human(self):
        world = reviewed()
        world.gh.fork_prs = [{"number": 1}]
        out = world.tick(at(2))
        self.assertEqual(world.outcomes[CID]["status"], effects.BLOCKED)
        self.assertIn("is open from riscv64: riseproject-upstreaming/ciso8601#1", world.outcomes[CID]["reason"])
        self.assertEqual(world.kinds(out), ["require_branch_intervention"])
        self.assertEqual((world.gh.fork_writes(), world.minted), ([], []))

    def test_an_invalid_series_is_never_charged_to_the_budget(self):
        world = reviewed()
        world.gh.push_failure = handoff.HandoffError("the lease write failed: HTTP 502")
        for minute in (2, 3):
            world.tick(at(minute))
        self.assertEqual(world.calls, 2)
        world.gh.push_failure = handoff.HandoffInvalid("the reviewed series does not rebuild")
        out = world.tick(at(4))
        self.assertEqual(world.kinds(out)[0], "return_for_repair")
        self.assertEqual(world.state, "development.agent_running")

    def test_every_effect_state_has_an_exit_when_its_calls_keep_failing(self):
        """A pause in between holds the count: no pass makes the effect while
        paused, and the resume continues to the exhaustion."""
        for state, effect, pending, exhaust, resume in self.CASES:
            with self.subTest(effect=effect):
                world = through(state)
                self.fail(world, state)
                world.tick(at(30))
                out = world.tick(at(36), comments=[comment("/upstreaming pause", cid=930)])
                # The call of this run failed; the pause of the same run
                # keeps its outcome unfolded.
                self.assertEqual((world.kinds(out), world.calls), (["pause"], 1))
                attempts = len(world.gh.writes())
                for later in (56, 76):
                    out = world.tick(at(later))
                    self.assertEqual((world.kinds(out), world.outcomes), ([], {}))
                self.assertEqual(len(world.gh.writes()), attempts)
                revision = world.record["revision"]
                out = world.tick(at(77), comments=[comment(
                    f'/upstreaming resume revision={revision} reason="x"', cid=931)])
                self.assertEqual(world.kinds(out), ["resume_pause"])
                rows, minute = [], 78
                while world.state == state:
                    rows += world.kinds(world.tick(at(minute)))
                    minute += 6
                    self.assertLess(minute, 600, f"stuck in {state}")
                self.assertEqual(rows, [exhaust])
                self.assertEqual(world.state, "handoff.waiting_human")
                self.assertEqual(world.record["pending_human_action"]["kind"], pending)
                self.fail(world, state, failing=False)
                out = world.tick(at(minute), comments=[comment(
                    f'/upstreaming resume revision={world.record["revision"]} reason="fixed"',
                    cid=950)])
                self.assertEqual(world.kinds(out), [resume])
                self.assertEqual((world.state, world.calls), (state, 0))
                world.tick(at(minute + 1))
                self.assertNotIn(world.state, (state, "handoff.waiting_human"))

    def test_the_rewrite_task_has_an_exit(self):
        for world, state in ((submitted(), REWRITE_STATE),):
            self.assertEqual(world.state, state)
            out = world.tick(at(1), comments=[comment("/upstreaming pause", cid=930)])
            self.assertEqual((world.kinds(out), world.state), (["pause"], REWRITE_DUE))
            self.assertIsNone(world.record["active_task"])
            revision = world.record["revision"]
            out = world.tick(at(2), comments=[comment(
                f'/upstreaming resume revision={revision} reason="x"', cid=931)])
            self.assertEqual(world.kinds(out), ["resume_pause", "request_submission_rewrite"])
        out = world.tick(at(3), comments=[comment(
            f'/upstreaming park revision={world.record["revision"]} reason="stuck"', cid=932)])
        self.assertEqual(world.kinds(out), ["park_contribution"])

    def test_park_applies_once_the_calls_are_spent(self):
        world = reviewed()
        world.gh.push_failure = handoff.HandoffError("the lease write failed: HTTP 502")
        for minute in (30, 36, 42):
            world.tick(at(minute))
        self.assertEqual(world.state, "handoff.waiting_human")
        out = world.tick(at(48), comments=[comment('/upstreaming park reason="stuck"', cid=951)])
        self.assertEqual(world.kinds(out), ["park_contribution"])


class TestSubmitWithoutAnAllocation(unittest.TestCase):
    def test_the_approval_is_recorded_and_the_rewrite_waits_for_the_allocation(self):
        world = World()
        with helpers.no_allocation():
            out = world.tick(at(0), comments=[comment(SUBMIT)])
        self.assertEqual(world.kinds(out), ["submit_upstream"])
        self.assertEqual(world.state, REWRITE_DUE)
        self.assertEqual(world.record["handoff_approval"]["evidence_ids"], [CI_EVIDENCE, PLAN])
        # Nothing of the handoff is due before the rewrite is accepted.
        self.assertIsNone(effects.due(world.record, world.policy, at(1),
                                      evidence=world.evidence))
        self.assertEqual((out.report["requested_effects"], out.report["effects"]), ([], []))
        out = world.tick(at(1))
        self.assertEqual(world.kinds(out), ["request_submission_rewrite"])
        self.assertEqual(world.state, REWRITE_STATE)
        self.assertEqual((world.gh.writes(), world.minted), ([], []))


class TestCandidateWorkflow(unittest.TestCase):
    def test_only_the_workflow_of_the_recorded_evidence_is_dispatched(self):
        record = {"last_ci_evidence_id": "ci-1"}

        def evidence(path):
            return {"ci-1": {"ci": {"workflow_path": path}}}

        self.assertEqual(handoff.candidate_workflow(
            record, evidence(".github/workflows/build.yml")), ".github/workflows/build.yml")
        for path in ("../../etc/passwd", ".github/workflows/../../x.yml",
                     ".github/workflows/a b.yml", "build.yml", None):
            self.assertIsNone(handoff.candidate_workflow(record, evidence(path)), path)
        self.assertIsNone(handoff.candidate_workflow(
            {"last_ci_evidence_id": None}, evidence(".github/workflows/build.yml")))
        self.assertIsNone(handoff.candidate_workflow(record, {}))


class TestCleanHeadCiDispatch(unittest.TestCase):
    """The build dispatches the project's required CI workflow on `riscv64`
    when it can, and reads its run back by head."""

    FORK = "riseproject-upstreaming/proj"
    PATH = ".github/workflows/build.yml"

    class Api:
        def __init__(self, text, runs=()):
            self.content = {"content": base64.b64encode(text.encode()).decode()}
            self.runs = list(runs)
            self.paths = []

        def get(self, path):
            self.paths.append(path)
            if "/contents/" in path:
                return self.content
            return {"workflow_runs": [dict(r) for r in self.runs]}

    def go(self, api, dispatch=None):
        return handoff.dispatch_clean_head_ci(api, fork=self.FORK, head=CLEAN,
                                              workflow_path=self.PATH, dispatch=dispatch,
                                              wait=lambda _s: None, readbacks=2)

    def test_dispatchable_workflows_are_read_as_data(self):
        yes = ["on: workflow_dispatch\n", "on: [push, workflow_dispatch]\n",
               "on:\n  workflow_dispatch:\n  pull_request:\n",
               "on:\n  workflow_dispatch:\n    inputs:\n      x:\n        default: a\n"
               "        required: true\n"]
        no = ["on: pull_request\n", "on:\n  pull_request:\n",
              "on:\n  workflow_dispatch:\n    inputs:\n      x:\n        required: true\n",
              "!!python/object/apply:os.system ['x']", "[", "x" * (600 * 1024)]
        for text in yes:
            self.assertTrue(handoff.workflow_dispatchable(text), text)
        for text in no:
            self.assertFalse(handoff.workflow_dispatchable(text), text[:40])

    def test_dispatch_and_readback(self):
        api = self.Api("on: [pull_request, workflow_dispatch]\n")
        calls = []

        def dispatch(path, body):
            calls.append((path, body))
            api.runs = [{"id": 7, "head_sha": CLEAN}]

        out = self.go(api, dispatch)
        self.assertEqual(out, {"ci_dispatch": handoff.DISPATCHED, "ci_workflow": self.PATH,
                               "ci_run_id": 7})
        self.assertEqual(calls, [(f"/repos/{self.FORK}/actions/workflows/build.yml/dispatches",
                                  {"ref": "refs/heads/riscv64"})])
        self.assertIn(f"/repos/{self.FORK}/contents/.github/workflows/build.yml?ref={CLEAN}",
                      api.paths)
        # The run is read by the branch and the exact head.
        self.assertIn(f"/repos/{self.FORK}/actions/workflows/build.yml/runs?branch=riscv64&"
                      f"head_sha={CLEAN}&per_page=20", api.paths)
        # A run that already exists for the head is not dispatched again: the
        # read comes first, so a pass after a failed read-back writes nothing.
        out = self.go(self.Api("on: workflow_dispatch\n", runs=[{"id": 8, "head_sha": CLEAN}]),
                       lambda *_a: self.fail("dispatched again"))
        self.assertEqual((out["ci_dispatch"], out["ci_run_id"]), (handoff.EXISTS, 8))
        # A run of another head is not the run of the clean head.
        with self.assertRaisesRegex(handoff.HandoffError, "no run"):
            self.go(self.Api("on: workflow_dispatch\n", runs=[{"id": 9, "head_sha": HEAD}]),
                    lambda *_a: None)

    def test_what_cannot_be_dispatched_or_read_back(self):
        out = self.go(self.Api("on: pull_request\n"), lambda *_a: self.fail("dispatched"))
        self.assertEqual(out["ci_dispatch"], handoff.UNSUPPORTED)
        self.assertEqual(handoff.dispatch_clean_head_ci(
            self.Api(""), fork=self.FORK, head=CLEAN, workflow_path=None,
            dispatch=None)["ci_dispatch"], handoff.UNSUPPORTED)
        with self.assertRaisesRegex(handoff.HandoffError, "no run"):
            self.go(self.Api("on: workflow_dispatch\n"), lambda *_a: None)
        with self.assertRaisesRegex(handoff.HandoffError, "dispatch failed"):
            self.go(self.Api("on: workflow_dispatch\n"),
                     lambda *_a: (_ for _ in ()).throw(RuntimeError("HTTP 403")))
        with self.assertRaisesRegex(handoff.HandoffError, "needs the CI token"):
            self.go(self.Api("on: workflow_dispatch\n"), None)

        class Unreadable(self.Api):
            def get(self, path):
                if "/contents/" in path:
                    raise collect.CollectError("HTTP 404")
                return super().get(path)

        out = self.go(Unreadable(""), lambda *_a: self.fail("dispatched"))
        self.assertEqual(out, {"ci_dispatch": handoff.UNSUPPORTED, "ci_workflow": self.PATH})

    def test_a_workflow_whose_dispatch_would_write_is_never_dispatched(self):
        text = ("on:\n  workflow_dispatch:\n  release:\n    types: [published]\n"
                "jobs:\n  publish:\n    runs-on: ubuntu-latest\n"
                "    permissions:\n      contents: write\n"
                "    steps:\n      - run: twine upload dist/*\n")
        self.assertTrue(handoff.workflow_dispatchable(text))
        with mock.patch("pipeline.provisioning.dispatch_problem", return_value="the job publish writes"):
            self.assertEqual(handoff.dispatch_refusal(text), "the job publish writes")
            out = self.go(self.Api(text), lambda *_a: self.fail("dispatched"))
        self.assertEqual(out, {"ci_dispatch": handoff.UNSUPPORTED, "ci_workflow": self.PATH,
                               "ci_reason": f"{self.PATH} is not dispatched: the job publish "
                                            "writes"})
        self.assertEqual(handoff.dispatch_refusal("["), "the workflow is not valid YAML")
        self.assertEqual(handoff.dispatch_refusal("- a\n"), "the workflow is not a mapping")

    def test_the_dispatch_is_recorded_on_the_record(self):
        """``clean_head_ci_dispatch``: what the build did for CI on the clean
        head, by head, and why nothing was dispatched."""
        record = {"clean_head_sha": CLEAN}
        cases = {
            handoff.NOT_NEEDED: ({}, False, None,
                                 "not_needed: the clean head has the tree of the candidate head"),
            handoff.DISPATCHED: ({"ci_workflow": self.PATH, "ci_run_id": 7}, True, 7,
                                 "dispatched: the required workflow was dispatched on the "
                                 "upstream branch"),
            handoff.EXISTS: ({"ci_workflow": self.PATH, "ci_run_id": "8"}, False, 8,
                             "exists: a run of the required workflow already exists for the head"),
            handoff.UNSUPPORTED: ({"ci_workflow": self.PATH}, False, None,
                                  "unsupported: the required workflow cannot be dispatched"),
        }
        for status, (extra, dispatched, run, reason) in cases.items():
            with self.subTest(status=status):
                recorded = handoff.ci_dispatch_record(
                    record, {"clean_head": CLEAN, "ci_dispatch": status, **extra})
                self.assertEqual(recorded, {"head_sha": CLEAN, "dispatched": dispatched,
                                            "reason": reason,
                                            "workflow": extra.get("ci_workflow"), "run_id": run})
                held = dict(record, clean_head_ci_dispatch=recorded)
                self.assertEqual(handoff.ci_dispatch_reason(held),
                                 "the required workflow cannot be dispatched"
                                 if status == handoff.UNSUPPORTED else None)
        refused = handoff.ci_dispatch_record(record, {
            "clean_head": CLEAN, "ci_dispatch": handoff.UNSUPPORTED, "ci_workflow": self.PATH,
            "ci_reason": f"{self.PATH} is not dispatched: the job publish writes"})
        held = dict(record, clean_head_ci_dispatch=refused)
        self.assertEqual(handoff.ci_dispatch_reason(held),
                         f"{self.PATH} is not dispatched: the job publish writes")
        # What was recorded for another head says nothing about this one.
        self.assertIsNone(handoff.ci_dispatch_reason(dict(held, clean_head_sha="e" * 40)))
        self.assertIsNone(handoff.ci_dispatch_reason(record))

    def test_ci_on_the_clean_head_is_missing_at_once_or_after_the_bounded_wait(self):
        hours = lifecycle.CLEAN_HEAD_CI_WAIT_HOURS
        self.assertEqual(hours, 12)
        since = at(0).isoformat()
        unsupported = handoff.ci_dispatch_record({}, {"clean_head": CLEAN,
                                                      "ci_dispatch": handoff.UNSUPPORTED})
        dispatched = handoff.ci_dispatch_record({}, {"clean_head": CLEAN, "ci_run_id": 7,
                                                     "ci_dispatch": handoff.DISPATCHED})
        record = {"clean_head_sha": CLEAN, "clean_head_ci_since": since, "updated_at": since}
        missing = lambda rec, minutes, runs: handoff.clean_head_ci_missing(  # noqa: E731
            rec, at(minutes).isoformat(), has_runs=runs)
        # A workflow that cannot be dispatched and has no run: at once.
        self.assertTrue(missing(dict(record, clean_head_ci_dispatch=unsupported), 1, False))
        # A run exists (a human started it): the bounded wait applies.
        self.assertFalse(missing(dict(record, clean_head_ci_dispatch=unsupported), 1, True))
        # What was recorded for another head does not end the wait.
        self.assertFalse(missing(dict(record, clean_head_sha="e" * 40,
                                      clean_head_ci_dispatch=unsupported), 1, False))
        for held in (dict(record, clean_head_ci_dispatch=dispatched), record):
            self.assertFalse(missing(held, hours * 60 - 1, False))
            self.assertTrue(missing(held, hours * 60, False))
            self.assertTrue(missing(held, hours * 60, True))
        # Without a recorded start, the wait counts from the last change.
        late = at(600).isoformat()
        self.assertFalse(missing({"clean_head_sha": CLEAN, "clean_head_ci_since": None,
                                  "updated_at": late}, hours * 60, False))


def no_runs(world):
    """No workflow run exists for any head of the fork."""
    world.gh.ci_snapshot = lambda _api, name, head, **_kw: collect.CiSnapshot(
        repository={"id": FORK["repository_id"], "full_name": name}, head_sha=head, runs=[],
        jobs_by_run={}, artifacts_by_run={})


class TestCleanHeadCi(unittest.TestCase):
    def built(self, world, minute=2):
        """The run that builds `riscv64`: the wait for CI on the clean head
        starts, and the next run observes it."""
        out = world.tick(at(minute))
        self.assertEqual(world.kinds(out), ["confirm_clean_head"])
        self.assertEqual((world.state, world.record["clean_head_ci_since"]),
                         (CI_STATE, at(minute).isoformat()))
        return out

    def test_a_failure_or_a_moved_head_returns_for_repair(self):
        world = reviewed()
        gate_evidence = world.record["last_ci_evidence_id"]
        world.gh.ci_state = "failure"
        # A failure after a pass is a new attempt: its evidence has a new id.
        world.gh.ci_attempt = 2
        self.built(world)
        out = world.tick(at(3))
        # The repair is requested in the same tick, on `riscv64-dev`.
        self.assertEqual(world.kinds(out), ["return_for_repair", "request_repair"])
        self.assertEqual(world.state, "development.agent_running")
        self.assertEqual(world.record["active_task"]["task"], "development_repair")
        failed = world.record["last_ci_evidence_id"]
        self.assertNotEqual(failed, gate_evidence)
        self.assertEqual(world.evidence[failed]["ci"]["head_sha"], HEAD)
        self.assertNotIn("candidate_head_sha", world.evidence[failed]["ci"])
        self.assertIn(failed, world.record["active_task"]["reason_ids"])
        self.assertIsNone(world.record.get("clean_head_ci_dispatch"))
        world = reviewed()
        no_runs(world)
        self.built(world)
        # `riscv64-dev` moving changes nothing here; `riscv64` moving does.
        world.gh.branches["riscv64-dev"] = "b" * 40
        self.assertEqual(world.kinds(world.tick(at(3))), [])
        # Pending CI on the clean head changes no record, tick after tick,
        # and no pass makes an effect for it.
        before = copy.deepcopy(world.record)
        world.tick(at(4))
        world.tick(at(5))
        self.assertEqual((world.record, world.outcomes), (before, {}))
        world.gh.branches["riscv64"] = "e" * 40
        world.gh.ci_snapshot = FakeGitHub.ci_snapshot.__get__(world.gh)
        kept = world.record["last_ci_evidence_id"]
        out = world.tick(at(6))
        # No CI verdict: the passing evidence of the candidate head is kept.
        self.assertEqual(world.kinds(out), ["return_for_repair", "request_patch"])
        returned = next(e for e in world.events if e["kind"] == "return_for_repair")
        self.assertEqual(returned["details"]["head"], "e" * 40)
        self.assertEqual(returned["details"]["kept_evidence_id"], kept)
        self.assertEqual(world.record["last_ci_evidence_id"], kept)

    def test_a_failure_on_another_tree_records_its_evidence(self):
        world = other_tree()
        gate_evidence = world.record["last_ci_evidence_id"]
        world.gh.ci_state = "failure"
        world.gh.ci_attempt = 3
        self.built(world)
        out = world.tick(at(3))
        self.assertEqual(world.kinds(out), ["return_for_repair", "request_repair"])
        self.assertEqual(world.gh.ci_heads[-1], CLEAN)
        returned = next(e for e in world.events if e["kind"] == "return_for_repair")
        failed = world.record["last_ci_evidence_id"]
        self.assertEqual(failed, returned["details"]["evidence_id"])
        self.assertNotEqual(failed, gate_evidence)
        ci = world.evidence[failed]["ci"]
        self.assertEqual((ci["head_sha"], ci["candidate_head_sha"]),
                         (CLEAN, world.record["fork"]["head_sha"]))
        self.assertTrue(world.evidence[failed]["limitations"][0].startswith(
            f"CI ran on the clean head {CLEAN} of `riscv64`"))
        self.assertIn(failed, world.record["active_task"]["reason_ids"])
        self.assertEqual(engine.recorded_failing_job(world.record, world.evidence[failed])[1],
                         "Build - ubuntu-24.04-riscv (riscv64)")

    def test_another_tree_needs_ci_on_the_clean_head(self):
        world = other_tree()
        self.built(world)
        # The build dispatched the required workflow on `riscv64` with the
        # token of the push: one mint for the effect.
        self.assertEqual(world.record["clean_head_ci_dispatch"], {
            "head_sha": CLEAN, "dispatched": True, "run_id": 31,
            "workflow": ".github/workflows/lint.yml",
            "reason": "dispatched: the required workflow was dispatched on the upstream branch"})
        self.assertEqual(world.gh.writes(), [
            ("PUSH", f"riscv64:->{CLEAN}"),
            ("POST", f"/repos/{FORK['name']}/actions/workflows/lint.yml/dispatches")])
        self.assertEqual(len(world.minted), 1)
        confirmed = world.events[-1]
        self.assertEqual(confirmed["details"]["ci_dispatch"],
                         world.record["clean_head_ci_dispatch"]["reason"])
        out = world.tick(at(3))
        self.assertEqual(world.kinds(out), ["accept_clean_head_ci"])
        self.assertEqual(world.gh.ci_heads[-1], CLEAN)
        self.assertEqual(world.evidence[world.record["last_ci_evidence_id"]]["ci"]["head_sha"], CLEAN)

    LOST = [{"annotation_level": "failure",
             "message": "The runner has received a shutdown signal."}]

    def interrupted(self, world, minute=3):
        """The observation of interrupted CI on the clean head: the row
        records the rerun the next pass requests."""
        out = world.tick(at(minute))
        self.assertEqual(world.kinds(out), ["rerun_interrupted_ci"])
        self.assertEqual(world.state, CI_STATE)
        return out

    def test_a_cancelled_job_is_rerun_on_the_ci_head(self):
        world = reviewed()
        world.gh.ci_state = "cancelled"
        self.built(world)
        self.interrupted(world)
        self.assertEqual(engine.head_reruns(world.record)["count"], 1)
        # CI was started again: the bounded wait for it starts again.
        self.assertEqual(world.record["clean_head_ci_since"], at(3).isoformat())
        self.assertNotIn("next_poll_at", world.record)
        # The reviewed series has the tree of the candidate head: its CI,
        # on `riscv64-dev`, is CI on the clean head.
        asked = world.record["ci_rerun"]
        self.assertEqual(asked, {"head_sha": HEAD, "evidence_id": asked["evidence_id"],
                                 "runs": [{"run_id": RUN_ID, "from_attempt": 1,
                                           "run_attempt": None}]})
        self.assertEqual(ci_rerun.pending(world.record), asked)
        self.assertEqual(effects.due(world.record, world.policy, at(4)), effects.CI_RERUN)
        self.assertEqual(ci_rerun.target_ref(world.record, HEAD), "riscv64-dev")
        # The next pass requests the rerun with a token of the one fork and
        # reads the new attempt back; the tick records it beside the table.
        minted = len(world.minted)
        world.gh.ci_state = "success"
        out = world.tick(at(4))
        rerun = f"/repos/{FORK['name']}/actions/runs/{RUN_ID}/rerun-failed-jobs"
        self.assertEqual(world.gh.writes()[-1], ("POST", rerun))
        self.assertEqual(len(world.minted), minted + 1)
        self.assertEqual(world.outcomes[CID], {
            "effect": "ci_rerun", "status": "confirmed", "contribution_id": CID,
            "revision": 6, "state": PREPARING, "head": HEAD,
            "runs": [{"run_id": RUN_ID, "from_attempt": 1, "run_attempt": 2}]})
        self.assertEqual(out.report["effects"], [
            {"contribution": CID, "effect": "ci_rerun", "status": "confirmed", "folded": True,
             "verb": "ci_rerun_recorded"}])
        self.assertEqual(world.record["ci_rerun"]["runs"],
                         [{"run_id": RUN_ID, "from_attempt": 1, "run_attempt": 2}])
        self.assertIsNone(ci_rerun.pending(world.record))
        # The snapshot of the new attempt decides, and nothing is requested
        # a second time.
        out = world.tick(at(5))
        self.assertEqual(world.kinds(out), ["accept_clean_head_ci"])
        self.assertEqual(world.state, PACKAGE_STATE)
        self.assertEqual([c for c in world.gh.writes() if c[1] == rerun], [("POST", rerun)])

    def test_a_snapshot_behind_the_rerun_and_passing_ci_behind_an_open_one_decide_nothing(self):
        world = reviewed()
        world.gh.ci_state = "cancelled"
        self.built(world)
        self.interrupted(world)
        # Passing CI while the rerun is still to be requested keeps the wait.
        world.gh.ci_state = "success"
        out = world.tick(at(4), outcomes={})
        self.assertEqual(world.kinds(out), [])
        self.assertEqual(out.report["observation"][0]["note"],
                         "CI on the clean head is behind a confirmed rerun")
        world.gh.ci_state = "cancelled"
        world.tick(at(5))
        self.assertEqual(world.record["ci_rerun"]["runs"][0]["run_attempt"], 2)
        snapshot = FakeGitHub.ci_snapshot

        def behind(gh, api, name, head):
            snap = snapshot(gh, api, name, head)
            snap.runs[0]["run_attempt"] = 1
            return snap

        # The new attempt is read back, but the snapshot still shows the
        # attempt before the rerun: nothing is decided from it.
        with mock.patch.object(FakeGitHub, "ci_snapshot", behind):
            out = world.tick(at(6))
        self.assertEqual((world.kinds(out), world.outcomes), ([], {}))
        self.assertEqual(out.report["observation"][0]["note"],
                         "CI on the clean head is behind a confirmed rerun")
        self.assertEqual(world.state, CI_STATE)

    def test_a_lost_runner_is_rerun_and_a_failure_returns_for_repair(self):
        world = reviewed()
        world.gh.ci_state = "failure"
        world.gh.annotations[1] = self.LOST
        self.built(world)
        self.interrupted(world)
        # Interrupted and failed: the failure returns for repair.
        world = reviewed()
        world.gh.ci_state = "cancelled"
        world.gh.ci_extra_jobs = [("Lint", "failure")]
        self.built(world)
        out = world.tick(at(3))
        self.assertEqual(world.kinds(out), ["return_for_repair", "request_repair"])

    def test_a_rerun_that_fails_is_asked_for_again_and_never_counted_in_github_failures(self):
        world = reviewed()
        world.gh.ci_state = "cancelled"
        self.built(world)
        self.interrupted(world)
        world.gh.rerun_error = 502
        out = world.tick(at(4))
        self.assertEqual((world.outcomes[CID]["status"], world.outcomes[CID]["reason"]),
                         (effects.FAILED, "the rerun is unconfirmed"))
        # No row; the request is cleared beside the table, so the next
        # observation of the interrupted jobs asks again within the budget.
        self.assertEqual((world.kinds(out), world.record["ci_rerun"], world.calls),
                         ([], None, 0))
        world.gh.rerun_error = None
        self.interrupted(world, 5)
        self.assertEqual(engine.head_reruns(world.record)["count"], 2)

    def test_the_budget_then_the_resume_restarts_the_count_and_the_wait(self):
        world = reviewed()
        world.gh.ci_state = "cancelled"
        self.built(world)
        confirmed = world.record["clean_head_ci_since"]
        minute = 3
        for _ in range(lifecycle.budget_limit("test_reruns", world.policy)):
            self.interrupted(world, minute)
            out = world.tick(at(minute + 1))
            self.assertEqual((world.kinds(out), world.outcomes[CID]["status"]),
                             ([], effects.CONFIRMED))
            minute += 2
        out = world.tick(at(minute))
        self.assertEqual(world.kinds(out), ["exhaust_test_reruns"])
        self.assertEqual(world.state, "handoff.waiting_human")
        pending = world.record["pending_human_action"]
        self.assertEqual((pending["kind"], pending["counter"]),
                         ("ci_interrupted", "test_reruns"))
        self.assertIsNone(world.record["ci_rerun"])
        # The resume, 13 hours after the confirm: the counter and the
        # bounded wait start again, and the next observation reruns.
        late = at(2 + 13 * 60)
        out = world.tick(late, comments=[comment(
            f'/upstreaming resume revision={world.record["revision"]} reason="runners back"',
            cid=993)])
        self.assertEqual(world.kinds(out), ["resume_handoff"])
        self.assertEqual(engine.head_reruns(world.record)["count"], 0)
        self.assertEqual(world.record["clean_head_ci_since"], late.isoformat())
        self.assertNotEqual(confirmed, late.isoformat())
        out = world.tick(late + timedelta(minutes=1))
        self.assertEqual(world.kinds(out), ["rerun_interrupted_ci"])
        self.assertEqual(world.state, CI_STATE)

    def test_a_pending_rerun_is_asked_for_once_and_not_requested_while_paused(self):
        world = reviewed()
        world.gh.ci_state = "cancelled"
        self.built(world)
        self.interrupted(world)
        asked = copy.deepcopy(world.record["ci_rerun"])
        writes = world.gh.writes()
        # A run without an effects pass: the observation takes no second row
        # for the same interrupted jobs.
        out = world.tick(at(4), outcomes={})
        self.assertEqual((world.kinds(out), world.record["ci_rerun"]), ([], asked))
        self.assertEqual(engine.head_reruns(world.record)["count"], 1)
        out = world.tick(at(5), outcomes={}, comments=[comment(
            f'/upstreaming pause revision={world.record["revision"]} reason="x"', cid=994)])
        self.assertIn("pause", world.kinds(out))
        # While paused the pass requests nothing.
        self.assertIsNone(effects.due(world.record, world.policy, at(6)))
        out = world.tick(at(6))
        self.assertEqual((world.kinds(out), world.outcomes, world.gh.writes()), ([], {}, writes))
        self.assertEqual(world.record["ci_rerun"], asked)
        out = world.tick(at(7), comments=[comment(
            f'/upstreaming resume revision={world.record["revision"]} reason="x"', cid=995)])
        self.assertEqual(world.kinds(out), ["resume_pause"])
        out = world.tick(at(8))
        self.assertEqual(world.outcomes[CID]["status"], effects.CONFIRMED)
        self.assertEqual(world.record["ci_rerun"]["runs"][0]["run_attempt"], 2)

    def test_interrupted_ci_with_no_completed_run_waits_twelve_hours(self):
        world = reviewed()
        world.gh.ci_state = "cancelled"
        snapshot = FakeGitHub.ci_snapshot

        def running(gh, api, name, head):
            snap = snapshot(gh, api, name, head)
            snap.runs[0]["status"] = "in_progress"
            return snap

        with mock.patch.object(FakeGitHub, "ci_snapshot", running):
            self.built(world)
            self.assertEqual(world.kinds(world.tick(at(3))), [])
            out = world.tick(at(3 + 12 * 60))
        self.assertEqual(world.kinds(out), ["require_clean_head_ci"])

    def test_a_workflow_that_cannot_be_dispatched_waits_for_a_human_at_once(self):
        world = other_tree()
        no_runs(world)
        world.gh.ci_dispatch = {"ci_dispatch": handoff.UNSUPPORTED,
                                "ci_workflow": ".github/workflows/lint.yml"}
        self.built(world)
        recorded = world.record["clean_head_ci_dispatch"]
        self.assertEqual((recorded["head_sha"], recorded["dispatched"], recorded["reason"]),
                         (CLEAN, False,
                          "unsupported: the required workflow cannot be dispatched"))
        out = world.tick(at(3))
        self.assertEqual(world.kinds(out), ["require_clean_head_ci"])
        self.assertEqual((world.state, world.record["pending_human_action"]["kind"]),
                         ("handoff.waiting_human", "clean_head_ci_missing"))
        self.assertEqual(world.events[-1]["details"]["why"],
                         "the required workflow cannot be dispatched")
        # Reminders apply; the resume observes CI on the clean head again.
        out = world.tick(at(0, "2026-11-27"))
        self.assertEqual(world.kinds(out), ["record_reminder"])
        world.gh.ci_snapshot = FakeGitHub.ci_snapshot.__get__(world.gh)
        out = world.tick(at(1, "2026-11-27"), comments=[comment(
            f'/upstreaming resume revision={world.record["revision"]} reason="ran CI"', cid=991)])
        self.assertEqual(world.kinds(out), ["resume_handoff"])
        out = world.tick(at(2, "2026-11-27"))
        self.assertEqual(world.kinds(out)[0], "accept_clean_head_ci")
        self.assertEqual(world.state, PACKAGE_STATE)

    def test_a_workflow_the_build_refuses_to_dispatch_names_why(self):
        world = other_tree()
        no_runs(world)
        why = ".github/workflows/lint.yml is not dispatched: the job publish writes"
        world.gh.ci_dispatch = {"ci_dispatch": handoff.UNSUPPORTED, "ci_reason": why,
                                "ci_workflow": ".github/workflows/lint.yml"}
        self.built(world)
        out = world.tick(at(3))
        self.assertEqual(world.kinds(out), ["require_clean_head_ci"])
        self.assertEqual(world.events[-1]["details"]["why"], why)

    def test_a_dispatched_run_that_never_completes_waits_after_the_bounded_wait(self):
        world = other_tree()
        no_runs(world)
        self.built(world)
        since = world.record["clean_head_ci_since"]
        self.assertEqual(world.kinds(world.tick(at(2 + 11 * 60))), [])
        out = world.tick(at(3 + 12 * 60))
        self.assertEqual(world.kinds(out), ["require_clean_head_ci"])
        out = world.tick(at(4 + 12 * 60), comments=[comment(
            f'/upstreaming resume revision={world.record["revision"]} reason="x"', cid=992)])
        self.assertEqual(world.kinds(out), ["resume_handoff"])
        self.assertNotEqual(world.record["clean_head_ci_since"], since)
        self.assertEqual(world.state, CI_STATE)



# Everything the handoff records, which a refresh of its wait clears.
HANDOFF_FIELDS = ("clean_head_sha", "clean_head_ci_evidence_id", "clean_head_ci_dispatch",
                  "clean_head_ci_since", "ci_rerun", "submission_rewrite_id", "handoff_request",
                  "handoff_approval", "pending_human_action")


class TestRefreshFromTheHandoffWait(unittest.TestCase):
    """`/upstreaming refresh` leaves `handoff.waiting_human` for complete
    planning: the cure of a clean head whose tree no CI ran on, because a
    debug commit changed more than workflow files and the required workflow
    cannot be dispatched."""

    def stuck(self):
        """A synthetic record in the situation: the rewritten series has
        another tree than the candidate head, no run exists for the clean
        head, and the required workflow has no `workflow_dispatch`."""
        world = other_tree()
        no_runs(world)
        world.gh.ci_dispatch = {"ci_dispatch": handoff.UNSUPPORTED,
                                "ci_workflow": ".github/workflows/tests.yml"}
        world.tick(at(2))
        out = world.tick(at(3))
        self.assertEqual(world.kinds(out), ["require_clean_head_ci"])
        self.assertEqual((world.state, world.record["pending_human_action"]["kind"]),
                         ("handoff.waiting_human", "clean_head_ci_missing"))
        return world

    def refresh(self, world, minute, cid, revision=None, **body):
        revision = world.record["revision"] if revision is None else revision
        extra = "".join(f" {k}={v}" for k, v in body.items())
        out = world.tick(at(minute), comments=[comment(
            f'/upstreaming refresh revision={revision}{extra} reason="re-plan"', cid=cid)])
        receipt = next(r for k, r in out.staged if k == "commands")
        return out, receipt

    def test_a_resume_asks_again_and_a_refresh_leaves_for_planning(self):
        world = self.stuck()
        out = world.tick(at(4), comments=[comment(
            f'/upstreaming resume revision={world.record["revision"]} reason="x"', cid=980)])
        self.assertEqual(world.kinds(out), ["resume_handoff"])
        out = world.tick(at(5))
        self.assertEqual(world.kinds(out), ["require_clean_head_ci"])
        self.assertEqual(world.record["pending_human_action"]["kind"], "clean_head_ci_missing")
        before = copy.deepcopy(world.record)
        self.assertIsNotNone(before["clean_head_ci_dispatch"])
        self.assertIsNotNone(before["clean_head_ci_since"])
        out, receipt = self.refresh(world, 6, 981)
        # The observation of the wait read the pull requests from `riscv64`.
        self.assertEqual(world.reports[-1]["observation"][0]["upstream_branch_pulls"], [])
        self.assertEqual(receipt["result"], "accepted", receipt)
        self.assertEqual(world.kinds(out), ["refresh_planning", "begin_provisioning"])
        self.assertEqual(world.state, "queued.provisioning")
        self.assertEqual(world.record["revision"], before["revision"] + 1)
        for name in HANDOFF_FIELDS:
            self.assertIsNone(world.record[name], name)
        self.assertEqual(world.record["budget"]["failed_tasks"], 0)
        self.assertEqual((world.record["refresh"]["from_phase"], world.record["refresh"]["head_sha"],
                          world.record["refresh"]["reason"]), ("handoff", HEAD, "re-plan"))
        self.assertEqual(world.record["fork"], FORK)
        # The upstream branch is left as it is.
        self.assertEqual(world.gh.branches["riscv64"], CLEAN)
        self.assertIsNone(engine.state_problem(world.record))

    def test_the_refresh_applies_for_every_pending_action_of_the_wait(self):
        waiting = self.stuck().record
        cmd = commands.parse(f'/upstreaming refresh revision={waiting["revision"]} reason="x"')
        kinds = lifecycle.pending_kinds("handoff.waiting_human")
        self.assertIn("clean_head_ci_missing", kinds)
        for kind in sorted(kinds):
            with self.subTest(pending=kind):
                rec = copy.deepcopy(waiting)
                rec["pending_human_action"] = dict(rec["pending_human_action"], kind=kind)
                got = helpers.apply_command(rec, cmd, branch_pulls=[])
                self.assertTrue(got.accepted, got.reason)
                self.assertEqual((got.verb, engine.state_key(got.record)),
                                 ("refresh_planning", "queued.idle"))
                for name in HANDOFF_FIELDS:
                    self.assertIsNone(got.record[name], name)
        # Paused, as every refresh.
        rec = dict(copy.deepcopy(waiting), paused=True, paused_by="human", paused_reason="x")
        got = helpers.apply_command(rec, cmd, branch_pulls=[])
        self.assertTrue(got.accepted, got.reason)
        self.assertTrue(got.record["paused"])

    def test_each_guard_refuses(self):
        waiting = self.stuck().record
        revision = waiting["revision"]
        cmd = commands.parse(f'/upstreaming refresh revision={revision} reason="x"')
        # A stale revision.
        stale = commands.parse(f'/upstreaming refresh revision={revision - 1} reason="x"')
        got = helpers.apply_command(waiting, stale, branch_pulls=[])
        self.assertFalse(got.accepted)
        self.assertIn("revision", got.reason)
        # A requested task, which the table never leaves in this wait.
        rec = dict(copy.deepcopy(waiting), active_task={"dedupe_key": "t"})
        self.assertIn("A task is requested", refusal(
            rec, "refresh_planning", policy=policy(), now=T0, command=cmd,
            facts={"upstream_branch_free"}))
        # A pull request open from `riscv64`, and a read that failed.
        for pulls, why in (([f"{FORK['name']}#3"], f"open: {FORK['name']}#3"),
                           (None, lifecycle.UPSTREAM_BRANCH_FREE)):
            with self.subTest(pulls=pulls):
                got = helpers.apply_command(waiting, cmd, branch_pulls=pulls)
                self.assertFalse(got.accepted)
                self.assertIn(lifecycle.UPSTREAM_BRANCH_FREE, got.reason)
                self.assertIn(why, got.reason)
        # `head` is read by no guard of the row.
        got = helpers.apply_command(waiting, commands.parse(
            f'/upstreaming refresh revision={revision} head={CLEAN} reason="x"'), branch_pulls=[])
        self.assertFalse(got.accepted)
        self.assertIn("`head` does not apply", got.reason)

    def test_an_open_pull_request_from_riscv64_refuses_it_through_the_tick(self):
        cases = (("upstream", lambda w: setattr(w.gh, "upstream", [upstream_pr()])),
                 ("fork", lambda w: setattr(w.gh, "fork_prs", [{"number": 3}])),
                 ("unread", lambda w: setattr(w.gh, "upstream_pull_requests", self.unread)))
        for name, arrange in cases:
            with self.subTest(case=name):
                world = self.stuck()
                arrange(world)
                before = copy.deepcopy(world.record)
                out, receipt = self.refresh(world, 4, 982)
                self.assertEqual(receipt["result"], "rejected")
                self.assertIn(lifecycle.UPSTREAM_BRANCH_FREE, receipt["reason"])
                self.assertEqual((world.kinds(out), world.record), ([], before))
                entry = world.reports[-1]["observation"][0]
                if name == "unread":
                    self.assertIn("HTTP 502", entry["upstream_branch_pulls_unavailable"])
                else:
                    self.assertEqual(len(entry["upstream_branch_pulls"]), 1)

    @staticmethod
    def unread(*_args, **_kwargs):
        raise collect.CollectError("HTTP 502")

    def test_the_next_commands_name_the_refresh(self):
        world = self.stuck()
        lines = status_ledger._command_lines(world.record)
        self.assertIn(f'/upstreaming refresh revision={world.record["revision"]} reason="..."',
                      lines)
        _what, action = status_ledger.PENDING_ENTRIES["clean_head_ci_missing"]
        self.assertEqual([verb for _text, verb in action.choices], ["resume", "refresh"])
        self.assertIn("more than workflow files", action.choices[1][0])


class TestCleanHeadRerun(unittest.TestCase):
    """The rerun of interrupted CI on the clean head, as the effects pass
    makes it: fenced by the head the CI is on and by `riscv64`."""

    def waiting(self, world, head):
        """``world`` waiting for CI on the clean head with a rerun of the run
        on ``head`` asked for."""
        no_runs(world)
        out = world.tick(at(2))
        self.assertEqual(world.kinds(out), ["confirm_clean_head"])
        world.record = dict(world.record, ci_rerun=ci_rerun.recorded(
            head, [{"run_id": RUN_ID, "from_attempt": 1}], "ci-1"))
        world.gh.ci_heads.append(head)
        return world

    def rerun(self, world, record=None, mint=None):
        minted = []
        with world.patched():
            receipt = ci_rerun.rerun_interrupted(
                record or world.record, world.evidence, read_api=world.gh,
                mint=mint or (lambda: minted.append(1) or "t"), sleep=lambda _s: None)
        return receipt, len(minted)

    def test_another_tree_reruns_on_riscv64_fenced_by_the_clean_head(self):
        world = self.waiting(other_tree(), CLEAN)
        self.assertEqual(ci_rerun.expected_head(world.record, world.evidence), CLEAN)
        self.assertEqual(ci_rerun.target_ref(world.record, CLEAN), "riscv64")
        # A moved `riscv64-dev` does not block it; a moved `riscv64` is stale.
        world.gh.branches["riscv64-dev"] = "b" * 40
        receipt, minted = self.rerun(world)
        self.assertEqual((receipt, minted), ({"status": "rerun", "runs": [
            {"run_id": RUN_ID, "from_attempt": 1, "run_attempt": 2}]}, 1))
        # The attempt already landed: it is recorded, with no request and no
        # token.
        writes = world.gh.writes()
        receipt, minted = self.rerun(world, mint=lambda: self.fail("minted"))
        self.assertEqual((receipt["status"], receipt["runs"][0]["run_attempt"], minted),
                         ("rerun", 2, 0))
        self.assertEqual(world.gh.writes(), writes)
        world.gh.ci_attempt = 1
        world.gh.branches["riscv64"] = "e" * 40
        receipt, minted = self.rerun(world, mint=lambda: self.fail("minted"))
        self.assertEqual((receipt, world.gh.writes()), ({"status": "stale", "runs": []}, writes))

    def test_the_same_tree_reruns_the_candidate_head(self):
        world = self.waiting(reviewed(), HEAD)
        self.assertEqual(ci_rerun.expected_head(world.record, world.evidence), HEAD)
        self.assertEqual(ci_rerun.target_ref(world.record, HEAD), "riscv64-dev")
        receipt, minted = self.rerun(world)
        self.assertEqual((receipt["status"], minted), ("rerun", 1))

    def test_only_the_rerun_of_the_current_clean_head_is_requested(self):
        world = self.waiting(reviewed(), HEAD)
        good = copy.deepcopy(world.record)
        stale = {
            "another state": {"phase": "handoff", "activity": "waiting_upstream_pr"},
            "another step": {"clean_head_ci_evidence_id": "ci-1-2-1"},
            "a rerun of the clean head, whose CI is the candidate head's": {
                "ci_rerun": ci_rerun.recorded(CLEAN, [{"run_id": RUN_ID, "from_attempt": 1}])},
            "no clean head": {"clean_head_sha": None},
        }
        for name, change in stale.items():
            with self.subTest(change=name):
                receipt, minted = self.rerun(world, dict(good, **change),
                                             mint=lambda: self.fail("minted"))
                self.assertEqual(receipt, {"status": "stale", "runs": []})
        # The run is on another head than the rerun names.
        world.gh.ci_heads.append("e" * 40)
        receipt, _ = self.rerun(world, mint=lambda: self.fail("minted"))
        self.assertEqual(receipt["status"], "stale")
        world.gh.ci_heads.append(HEAD)
        # A fork that is not read under its recorded identity is refused.
        other = copy.deepcopy(good)
        other["fork"]["repository_id"] = 1
        with self.assertRaisesRegex(ci_rerun.RerunError, "fork identity changed"):
            self.rerun(world, other, mint=lambda: self.fail("minted"))
        self.assertEqual([c for c in world.gh.writes() if "rerun" in c[1]], [])
        with self.assertRaises(ci_rerun.RerunError):
            self.rerun(world, dict(good, ci_rerun=None))
        # Through the pass: a stale rerun is an outcome that mints nothing.
        world.gh.branches["riscv64"] = "e" * 40
        minted = len(world.minted)
        outcome = world.effects(at(3))[CID]
        self.assertEqual((outcome["effect"], outcome["status"], outcome["head"]),
                         (effects.CI_RERUN, effects.STALE, HEAD))
        self.assertEqual(len(world.minted), minted)

    def test_a_stale_or_failed_rerun_clears_the_request_beside_the_table(self):
        world = self.waiting(reviewed(), HEAD)
        asked = copy.deepcopy(world.record)
        for status in (effects.STALE, effects.FAILED):
            with self.subTest(status=status):
                world.record = copy.deepcopy(asked)
                out = world.tick(at(3), outcomes=world.outcome(
                    effects.CI_RERUN, status, head=HEAD, reason=f"the rerun is {status}"))
                self.assertEqual(world.kinds(out), [])
                self.assertEqual((world.record["ci_rerun"], world.calls, world.state),
                                 (None, 0, CI_STATE))
                self.assertTrue(out.report["effects"][0]["folded"])
        # A confirmed rerun records the attempts that were read back.
        world.record = copy.deepcopy(asked)
        runs = [{"run_id": RUN_ID, "from_attempt": 1, "run_attempt": 2}]
        world.tick(at(3), outcomes=world.outcome(effects.CI_RERUN, effects.CONFIRMED, head=HEAD,
                                                 runs=runs))
        self.assertEqual(world.record["ci_rerun"],
                         {"head_sha": HEAD, "evidence_id": "ci-1", "runs": runs})
        self.assertTrue(ci_rerun.awaited(world.record, HEAD, {RUN_ID: 1}))
        self.assertFalse(ci_rerun.awaited(world.record, HEAD, {RUN_ID: 2}))


class TestLockedWait(unittest.TestCase):
    def test_the_table_gives_it_exactly_four_exits(self):
        exits = sorted(e.verb for e in lifecycle.state_edges("handoff.waiting_upstream_pr")
                       if e.target != "handoff.waiting_upstream_pr")
        self.assertEqual(exits, ["refresh_planning", "retract_submission", "verify_upstream_pr",
                                 "withdraw_deleted_issue"])
        self.assertEqual(lifecycle.LIFECYCLE["handoff.waiting_upstream_pr"].kind, "locked")

    def test_nothing_else_leaves_it(self):
        world = through("handoff.waiting_upstream_pr")
        before = copy.deepcopy(world.record)
        revision = before["revision"]
        refused = {
            f'/upstreaming park revision={revision} reason="x"': "does not apply",
            f'/upstreaming abandon revision={revision} reason="x"': "does not apply",
            f'/upstreaming resume revision={revision} reason="x"': "not paused",
            f"/upstreaming submit-upstream revision={revision} head={HEAD}": "does not apply",
            f"/upstreaming retract-pr revision={revision} head={HEAD}": "not the clean head",
            f'/upstreaming refresh revision={revision} reason="x"': "not the clean head",
        }
        for n, (body, why) in enumerate(refused.items()):
            with self.subTest(body=body):
                out = world.tick(at(30 + n), comments=[comment(body, cid=960 + n)])
                receipt = next(r for k, r in out.staged if k == "commands")
                self.assertEqual(receipt["result"], "rejected")
                self.assertIn(why, receipt["reason"])
                self.assertEqual(world.record, before)
        world.gh.branches["riscv64"] = "f" * 40
        world.gh.upstream = [upstream_pr(user={"id": STRANGER["id"], "login": "stranger"}),
                             upstream_pr(number=206, base={"ref": "main"})]
        writes = world.gh.writes()
        out = world.tick(at(40))
        self.assertEqual(world.kinds(out), ["record_audit_observation"])
        self.assertEqual(world.record, before)
        self.assertEqual(world.kinds(world.tick(at(41))), [])
        # The wait makes no effect: the moved branch is neither rewritten nor
        # is a second package posted.
        self.assertIsNone(effects.due(world.record, world.policy, at(41),
                                      evidence=world.evidence))
        for key in ("effects", "requested_effects"):
            self.assertEqual(world.reports[-1][key], [], key)
        self.assertEqual(world.gh.writes(), writes)
        self.assertIsNone(refusal(world.record, "record_late_effect", policy=world.policy,
                                         now=T0, facts={"result_mismatch"}))
        # An outcome of an effect is not folded there.
        out = world.tick(at(42), outcomes=world.outcome(effects.UPSTREAM_BRANCH, effects.REPAIR,
                                                        reason="x"))
        self.assertEqual((world.kinds(out), world.record), ([], before))

    def test_retract_leaves_riscv64_and_the_next_submission_replaces_it(self):
        world = through("handoff.waiting_upstream_pr")
        out = world.tick(at(30), comments=[comment(
            f"/upstreaming retract-pr revision=6 head={CLEAN}", cid=970)])
        self.assertEqual(world.kinds(out), ["retract_submission", "request_patch"])
        self.assertEqual((world.state, world.record["revision"]), ("development.agent_running", 7))
        for name in ("pending_human_action", "handoff_request", "handoff_approval"):
            self.assertIsNone(world.record[name])
        self.assertEqual(world.gh.branches, {"riscv64-dev": HEAD, "riscv64": CLEAN})
        self.assertNotIn("reminders", world.tick(at(0, "2026-12-01")).report["controller"])
        self.assertEqual([c[0] for c in world.gh.writes()], ["PUSH", "POST"])

        world = through("handoff.waiting_upstream_pr")
        out = world.tick(at(30), comments=[comment(
            f'/upstreaming refresh revision=6 head={CLEAN} reason="new base"', cid=971)])
        self.assertEqual(world.kinds(out), ["refresh_planning", "begin_provisioning"])
        self.assertEqual(world.state, "queued.provisioning")
        self.assertEqual(world.record["refresh"]["head_sha"], HEAD)
        self.assertEqual(world.record["fork"], FORK)
        self.assertEqual(world.gh.branches["riscv64"], CLEAN)

    def test_a_second_submission_replaces_riscv64_under_the_lease(self):
        world = through("handoff.waiting_upstream_pr")
        world.tick(at(30), comments=[comment(
            f"/upstreaming retract-pr revision=6 head={CLEAN}", cid=970)])
        # Development continues on `riscv64-dev`, CI passes again, and a new
        # submission is reviewed and built.
        self.assertEqual(world.state, "development.agent_running")
        world.record = take(
            world.record, "record_pushed_patch", policy=world.policy, now=T0,
            facts={"patch_pushed"}).record
        out = world.tick(at(31))
        self.assertEqual(world.state, "handoff.awaiting_submission", world.kinds(out))
        out = world.tick(at(32), comments=[comment(
            f"/upstreaming submit-upstream revision={world.record['revision']} head={HEAD}", cid=972)])
        second = "c2" * 20
        world.gh.messages[second] = REVIEWED_MESSAGE + "\n\nSigned-off-by: a <a@b.c>"
        world.gh.trees[second] = TREE
        out = world.tick(at(33), publications=[world.rewrite_outcome(
            head=second, commits=[{"message": world.gh.messages[second], "tree": TREE}])])
        self.assertEqual(world.kinds(out), ["accept_submission_rewrite"])
        out = world.tick(at(34))
        self.assertEqual(world.kinds(out)[0], "confirm_clean_head")
        self.assertEqual(world.gh.fork_writes()[-1], ("PUSH", f"riscv64:{CLEAN}->{second}"))
        # The package of the first submission is not the package of this one.
        world.tick(at(35))
        out = world.tick(at(36))
        self.assertEqual(world.kinds(out), ["confirm_submission_package"])
        self.assertEqual((len(world.gh.comments), world.outcomes[CID]["existing"]), (2, False))

    def test_pause_keeps_the_wait_and_suppresses_reminders(self):
        world = through("handoff.waiting_upstream_pr")
        out = world.tick(at(30), comments=[comment('/upstreaming pause reason="away"', cid=972)])
        self.assertEqual((world.kinds(out), world.state), (["pause"], "handoff.waiting_upstream_pr"))
        self.assertNotIn("reminders", world.tick(at(0, "2026-12-03")).report["controller"])
        # While paused the opened PR is read but not verified (that moves the
        # record on); the resume takes the next step.
        world.gh.upstream = [upstream_pr()]
        out = world.tick(at(1, "2026-12-03"))
        self.assertEqual(world.kinds(out), [])
        revision = world.record["revision"]
        out = world.tick(at(2, "2026-12-03"), comments=[comment(
            f'/upstreaming resume revision={revision} reason="back"', cid=973)])
        self.assertEqual(world.kinds(out)[0], "resume_pause")
        out = world.tick(at(3, "2026-12-03"))
        self.assertEqual(world.kinds(out), ["verify_upstream_pr"])


class TestReminders(unittest.TestCase):
    def test_the_locked_wait_reminder_carries_the_package_and_the_head(self):
        world = through("handoff.waiting_upstream_pr")
        [posted] = world.gh.comments.values()
        package_url = world.record["handoff_request"]["comment_url"]
        self.assertEqual(package_url, posted["html_url"])
        self.assertEqual(world.kinds(world.tick(at(0, "2026-11-25"))), [])
        out = world.tick(at(5, "2026-11-26"))
        self.assertEqual(world.kinds(out), ["record_reminder"])
        event = world.events[-1]
        self.assertEqual((event["details"]["package_url"], event["details"]["submitter"],
                          event["details"]["mismatch"]), (package_url, OWNER["login"], None))
        self.assertEqual(event["details"]["bound_to"], {"revision": 6, "head": CLEAN})
        self.assertEqual(controller.reminder_details(world.record, None, world.policy)
                         ["package_url"], package_url)
        text = status_ledger.render(event, world.record, "https://run")
        self.assertIn(f"Submitter: @{OWNER['login']}.", text)
        self.assertIn(f"]({package_url})", text)
        self.assertIn(f"`{CLEAN}`", text)
        self.assertIn("Pending human action: `open_upstream_pr`", text)
        self.assertNotIn("Observed:", text)
        self.assertIn(f"/upstreaming retract-pr revision=6 head={CLEAN}", text)
        world.gh.branches["riscv64"] = "f" * 40
        world.tick(at(0, "2026-12-02"))
        out = world.tick(at(10, "2026-12-01"))
        reminder = [e for e in world.events if e["kind"] == "record_reminder"][-1]
        self.assertIn("`riscv64` resolves to", reminder["details"]["mismatch"] or "")
        text = status_ledger.render(reminder, world.record, "https://run")
        self.assertIn("Observed: `", text)
        self.assertIn("'riscv64' resolves to", text)
        self.assertNotIn(chr(0x2014), text)


class TestPullRequestDiscovery(unittest.TestCase):
    def setUp(self):
        self.record = through("handoff.waiting_upstream_pr").record
        self.authority = policy()["command_authority"]["actor_ids"]

    def test_each_filter(self):
        cases = {
            "repository": upstream_pr(base={"repo": {"id": 1}}),
            "base": upstream_pr(base={"ref": "master2"}),
            "fork": upstream_pr(head={"repo": {"id": 2}}),
            "development branch": upstream_pr(head={"ref": "riscv64-dev", "sha": HEAD}),
            "ref": upstream_pr(head={"ref": "main"}),
            "author": upstream_pr(user={"id": STRANGER["id"], "login": "stranger", "type": "User"}),
            "bot": upstream_pr(user={"id": OWNER["id"], "login": "x[bot]", "type": "Bot"}),
            "closed": upstream_pr(state="closed"),
        }
        for name, pr in cases.items():
            with self.subTest(rejected=name):
                matching, rejected = handoff.matching_upstream_prs(
                    self.record, [handoff.normalize_pull(pr)], self.authority)
                self.assertEqual((matching, len(rejected)), ([], 1))
        matching, rejected = handoff.matching_upstream_prs(
            self.record, [handoff.normalize_pull(upstream_pr())], self.authority)
        self.assertEqual((len(matching), rejected), (1, []))
        self.assertEqual(handoff.upstream_pr_value(matching[0]), {
            "id": 777, "number": 205, "url": "https://github.com/closeio/ciso8601/pull/205",
            "head_repository_id": FORK["repository_id"], "head_ref": "riscv64", "head_sha": CLEAN,
            "base_ref": "master", "registered_by": {"id": OWNER["id"], "login": OWNER["login"]}})

    def test_each_mismatch_names_its_reason(self):
        why = lambda **over: handoff.pull_mismatch(  # noqa: E731
            self.record, handoff.normalize_pull(upstream_pr(**over)), self.authority)
        self.assertIsNone(why())
        self.assertEqual(why(state="closed"), "#205 is closed without a merge")
        self.assertIsNone(why(state="closed", merged_at="2026-11-24T00:00:00Z"))
        self.assertEqual(why(base={"repo": {"id": 1}}),
                         "#205 is not against the upstream repository")
        self.assertEqual(why(base={"ref": "main"}), "#205 targets the base 'main', not 'master'")
        self.assertEqual(why(head={"repo": {"id": 2}}), "#205 is not from the contribution fork")
        self.assertEqual(why(head={"ref": "riscv64-dev"}),
                         "#205 is from the branch 'riscv64-dev', not 'riscv64'")
        # The branch identifies the PR, whatever commit it is at.
        self.assertIsNone(why(head={"sha": HEAD}))
        self.assertEqual(why(user={"type": "Bot"}), "#205 is not authored by an authorized human")

    def test_a_renamed_base_is_a_candidate_only_under_its_new_name(self):
        renamed = handoff.normalize_pull(upstream_pr(base={"ref": "main"}))
        exact = handoff.normalize_pull(upstream_pr())
        stranger = handoff.normalize_pull(upstream_pr(
            base={"ref": "main"}, user={"id": STRANGER["id"], "login": "stranger"}))
        self.assertEqual(handoff.renamed_base_candidates(
            self.record, [renamed, exact, stranger], self.authority), [renamed])
        self.assertIsNone(handoff.pull_mismatch(self.record, renamed, self.authority,
                                                base_ref="main"))

    def test_what_the_wait_observed_is_keyed_and_stated_once(self):
        record = self.record
        self.assertIsNone(handoff.observation_key(CLEAN, record, [], 1))
        self.assertIsNone(handoff.mismatch_text(CLEAN, record, [], 0))
        moved = handoff.observation_key("f" * 40, record, [], 0)
        self.assertRegex(moved, r"^[0-9a-f]{24}$")
        self.assertEqual(moved, handoff.observation_key("f" * 40, record, [], 1))
        self.assertNotEqual(moved, handoff.observation_key("f" * 40, record, ["#9 is not open"], 0))
        self.assertEqual(handoff.observation_key(CLEAN, record, ["b", "a"], 0),
                         handoff.observation_key(CLEAN, record, ["a", "b"], 0))
        self.assertNotEqual(handoff.observation_key(CLEAN, record, [], 2), None)
        self.assertEqual(handoff.mismatch_text("f" * 40, record, ["#9 is not open"], 2),
                         f"the branch `riscv64` resolves to `{'f' * 40}`, not the requested head; "
                         "#9 is not open; 2 pull requests match; none is verified")

    def test_a_pr_whose_branch_was_updated_is_verified_at_its_head(self):
        world = through("handoff.waiting_upstream_pr")
        updated = "f" * 40
        world.gh.branches["riscv64"] = updated
        world.gh.upstream = [upstream_pr(head={"sha": updated})]
        out = world.tick(at(30))
        self.assertEqual(world.kinds(out), ["verify_upstream_pr"])
        self.assertEqual(world.state, "upstream_review.waiting_ci_or_review")
        self.assertEqual(world.record["upstream_pr"]["head_sha"], updated)

    def test_a_pr_merged_before_it_was_read_is_verified_then_recorded_merged(self):
        for branch in ("updated", "deleted"):
            with self.subTest(branch):
                world = through("handoff.waiting_upstream_pr")
                head = "f" * 40
                if branch == "deleted":
                    del world.gh.branches["riscv64"]
                else:
                    world.gh.branches["riscv64"] = head
                merged = upstream_pr(head={"sha": head}, state="closed", merge_commit_sha="d" * 40,
                                     merged_at=at(29).isoformat(), updated_at=at(29).isoformat())
                world.gh.closed = [merged]
                out = world.tick(at(30))
                self.assertEqual(world.kinds(out), ["verify_upstream_pr"])
                self.assertEqual(world.record["upstream_pr"]["head_sha"], head)
                self.assertTrue(world.events[-1]["details"]["merged"])
                world.gh.upstream = [merged]
                out = world.tick(at(31))
                self.assertEqual(world.kinds(out), ["record_merge"])
                self.assertEqual(world.state, "release_wait.idle")
                self.assertEqual(world.record["merge"]["merge_sha"], "d" * 40)

    def test_a_closed_pr_that_is_not_of_this_submission_verifies_nothing(self):
        old = "2026-01-01T00:00:00Z"
        for name, pr in (
                ("merged before the package",
                 upstream_pr(state="closed", merged_at=old, updated_at=at(29).isoformat())),
                ("closed without a merge",
                 upstream_pr(state="closed", updated_at=at(29).isoformat()))):
            with self.subTest(name):
                world = through("handoff.waiting_upstream_pr")
                world.gh.closed = [pr]
                self.assertEqual(world.kinds(world.tick(at(30))), [])
                self.assertEqual(world.state, "handoff.waiting_upstream_pr")

    def test_ambiguous_candidates_verify_nothing(self):
        world = through("handoff.waiting_upstream_pr")
        world.gh.upstream = [upstream_pr(), upstream_pr(id=778, number=206)]
        out = world.tick(at(30))
        self.assertEqual(world.kinds(out), ["record_audit_observation"])
        self.assertEqual(world.state, "handoff.waiting_upstream_pr")
        self.assertIn("2 pull requests match", world.events[-1]["details"]["mismatch"])

    def test_a_draft_or_another_authorized_human_is_a_compatible_author(self):
        other = {"id": 4242, "login": "co-maintainer", "type": "User"}
        authority = list(self.authority) + [other["id"]]
        for name, pr in (("draft", upstream_pr(draft=True)),
                         ("not the requester", upstream_pr(user=other))):
            with self.subTest(name):
                matching, rejected = handoff.matching_upstream_prs(
                    self.record, [handoff.normalize_pull(pr)], authority)
                self.assertEqual((len(matching), rejected), (1, []))
        matching, rejected = handoff.matching_upstream_prs(
            self.record, [handoff.normalize_pull(upstream_pr(user=other))], self.authority)
        self.assertEqual((matching, len(rejected)), ([], 1))


class TestApprovalKept(unittest.TestCase):
    """A return to development and a failed review keep `handoff_approval`:
    their rows clear the clean head, the rewrite, the request and the pending
    action only, and the next `submit_upstream` replaces the approval."""

    def test_the_rows_do_not_clear_the_approval(self):
        for verb in ("reject_submission_rewrite", "return_for_repair"):
            with self.subTest(verb=verb):
                [row] = [t for (v, _), t in lifecycle.LIFECYCLE[PREPARING].transitions.items()
                         if v == verb]
                self.assertNotIn("handoff_approval", row.effects.clears)
                self.assertIn("handoff_request", row.effects.clears)

    def test_a_failed_rewrite_and_a_moved_clean_head_keep_it(self):
        world = submitted()
        approval = copy.deepcopy(world.record["handoff_approval"])
        world.tick(at(2), publications=[world.rewrite_outcome("fail", ["no"])])
        self.assertEqual(world.state, "development.agent_running")
        self.assertEqual(world.record["handoff_approval"], approval)
        world = reviewed()
        approval = copy.deepcopy(world.record["handoff_approval"])
        world.gh.ci_state = "failure"
        world.gh.ci_attempt = 2
        world.tick(at(2))
        world.tick(at(3))
        self.assertEqual(world.state, "development.agent_running")
        self.assertEqual(world.record["handoff_approval"], approval)
        # A series that does not rebuild, and a moved clean head.
        world = reviewed()
        world.tick(at(2), outcomes=world.outcome(effects.UPSTREAM_BRANCH, effects.REPAIR,
                                                 reason="the reviewed series does not rebuild"))
        self.assertEqual((world.state, world.record["handoff_approval"]),
                         ("development.agent_running", approval))
        world = through(PACKAGE_STATE)
        world.gh.branches["riscv64"] = "d" * 40
        world.tick(at(30))
        self.assertEqual((world.state, world.record["handoff_approval"]),
                         ("development.agent_running", approval))


def package_args(record, review_data=None, commits=None, **over):
    """The inputs of the package for the live record: the reviewed series is
    the series of `riscv64` whose messages the review names."""
    compare = json.loads((FIXTURES / "fork-compare.json").read_text())
    commits = commits or [{"sha": CLEAN, "message": REVIEWED_MESSAGE}]
    data = {"verdict": "pass", "reasons": [], "approved_head": HEAD, "base_sha": BASE,
            "title": TITLE, "body": BODY, "head": CLEAN, "clean_tree": TREE,
            "candidate_tree": TREE, "series_digest": "5" * 64,
            "commits": [{"message": c["message"], "tree": TREE} for c in commits],
            "artifact": {"run_id": "91010", "artifact_id": 9101}}
    data.update(review_data or {})
    args = {"plan": load("plan.json"), "ci": load("evidence-ci.json"),
            "review": {"evidence_id": record.get("submission_rewrite_id") or "r", "data": data},
            "commits": commits, "files": [f["filename"] for f in compare["files"]]}
    args.update(over)
    return args


class TestPackage(unittest.TestCase):
    def inputs(self, **over):
        record = through(PACKAGE_STATE).record
        return record, package_args(record, **over)

    def test_deterministic_and_complete(self):
        record, args = self.inputs()
        one, two = handoff.build_package(record, **args), handoff.build_package(copy.deepcopy(record), **args)
        self.assertEqual(one, two)
        self.assertEqual((one["title"], one["body"]), (TITLE, BODY))
        comment = one["comment"]
        for part in (f"`closeio/ciso8601` (id `{UPSTREAM_ID}`), base `master`",
                     f"`riseproject-upstreaming/ciso8601` (id `{FORK['repository_id']}`), branch "
                     f"`riscv64`, built from the reviewed series of the approved head `{HEAD}` of "
                     "`riscv64-dev` (development PR [`riseproject-upstreaming/ciso8601#2`]"
                     "(https://github.com/riseproject-upstreaming/ciso8601/pull/2), which stays open)",
                     f"Exact head: `{CLEAN}`",
                     f"- Approval: `comment-900`; plan evidence: `{PLAN}`; rewrite evidence: "
                     f"`{record['submission_rewrite_id']}`",
                     "19 required jobs executed and passed, including "
                     "`Build - ubuntu-24.04-riscv (riscv64)`",
                     f"on `{HEAD}`, the candidate head with the same tree",
                     "use the one in the latest entry on this issue",
                     f"/upstreaming retract-pr revision=6 head={CLEAN}",
                     "  ```text\n  No CLA/DCO", "`CHANGELOG.md`", "If your account cannot open",
                     "and read the title and description", one["marker"]):
            self.assertIn(part, comment)
        # The first thing a human reads is the action, the link, and the title.
        shown, folded = comment.split("<details>\n<summary>Description</summary>")
        self.assertIn("**Your action:** Open the upstream pull request from the form below", shown)
        self.assertIn("**[Open the prefilled pull request form](", shown)
        self.assertEqual(comment.count("<details>"), 2)
        for part in ("Do not add commits to the branch or edit files in the form.",
                     "Another head, or a change the series needs (a CHANGELOG entry, a sign-off)? "
                     "Do not submit. Withdraw this package instead with this command:\n\n"
                     f"  ```text\n  /upstreaming retract-pr revision=6 head={CLEAN}\n  ```",
                     "Steps outside the series (such as signing a CLA)"):
            self.assertIn(part, comment)
        for retired in ("closed", "copy its required parts", "riscv64-dev:", "operation",
                        "op-"):
            self.assertNotIn(retired, comment)
        self.assertTrue(comment.endswith(one["marker"]))
        self.assertEqual(one["marker"], f"<!-- upstreaming-submission:{CID}:r6:{CLEAN} -->")
        self.assertEqual(one["marker"], handoff.submission_marker(record))
        self.assertEqual(one["digest"], hashlib.sha256(comment.encode()).hexdigest())
        self.assertNotIn(chr(0x2014), comment)
        # A resumed record names its current revision in the retract command.
        later = handoff.build_package(dict(record, revision=9), **args)
        self.assertIn(f"/upstreaming retract-pr revision=9 head={CLEAN}", later["comment"])
        self.assertEqual(later["marker"], one["marker"])

    def test_the_series_must_be_the_reviewed_series(self):
        record, args = self.inputs()
        with self.assertRaisesRegex(handoff.HandoffError, "not the reviewed series"):
            handoff.build_package(record, **dict(args, commits=[{"sha": CLEAN, "message": "Other"}]))
        with self.assertRaises(handoff.HandoffError):
            handoff.build_package(record, **dict(args, commits=[]))
        with self.assertRaises(handoff.HandoffError):
            handoff.build_package(record, **package_args(
                record, commits=[{"sha": CLEAN, "message": "{debug} x"}]))

    def test_the_inputs_are_read_from_committed_state_and_the_fork(self):
        world = through(PACKAGE_STATE)
        record, evidence = world.record, world.evidence

        def inputs(record=record, evidence=evidence):
            with world.patched():
                return handoff.package_inputs(evidence, record, world.gh)

        found = inputs()
        self.assertEqual((found["plan"], found["ci"], found["review"]),
                         (evidence[PLAN], evidence[CI_EVIDENCE],
                          evidence[record["submission_rewrite_id"]]))
        self.assertEqual(found["commits"], [{"sha": CLEAN, "message": REVIEWED_MESSAGE}])
        self.assertEqual(found["files"], [".github/workflows/build-wheels.yml", "pyproject.toml"])
        self.assertIn(("GET", f"{FORK_PATH}/compare/{BASE}...{CLEAN}"), world.gh.calls)
        refused = {
            "no plan": (dict(record, plan_evidence_id=None), evidence, "names no evidence"),
            "no CI evidence": (record, {k: v for k, v in evidence.items() if k != CI_EVIDENCE},
                               "names no evidence"),
            "no rewrite": (dict(record, submission_rewrite_id=None), evidence,
                           "names no evidence"),
            "another clean head": (dict(record, clean_head_sha="e" * 40), evidence,
                                   "not the reviewed series signed: commit e{12} does not "
                                   "have the reviewed tree"),
            "another approved head": (
                dict(record, handoff_approval=dict(record["handoff_approval"], head="e" * 40)),
                evidence, "no accepted submission rewrite"),
        }
        other_ci = copy.deepcopy(evidence)
        other_ci[CI_EVIDENCE]["ci"]["head_sha"] = "e" * 40
        refused["CI of another head"] = (record, other_ci, "not for the clean head")
        # A clean head with the reviewed message and another tree.
        world.gh.messages["e" * 40], world.gh.trees["e" * 40] = REVIEWED_MESSAGE, "9" * 40
        for name, (rec, ev, why) in refused.items():
            with self.subTest(refused=name), self.assertRaisesRegex(handoff.HandoffError, why):
                inputs(rec, ev)
        # The clean series must be the reviewed one, commit for commit, signed.
        review = evidence[record["submission_rewrite_id"]]["data"]
        signed = {"sha": CLEAN, "commit": {"message": REVIEWED_MESSAGE + "\n",
                                           "tree": {"sha": TREE},
                                           "verification": {"verified": True}}}
        self.assertIsNone(handoff.signed_series_problem([signed], review))
        unsigned = copy.deepcopy(signed)
        unsigned["commit"]["verification"] = {"verified": False, "reason": "unsigned"}
        reworded = copy.deepcopy(signed)
        reworded["commit"]["message"] = "other"
        for commits, why in (([unsigned], "is not signed"), ([reworded], "reviewed message"),
                             ([signed, signed], "2 commits")):
            with self.subTest(why=why):
                self.assertIn(why, handoff.signed_series_problem(commits, review))
        # A series that is not read in full is not packaged.
        for change in ({"behind_by": 1}, {"total_commits": handoff.MAX_COMMITS + 1}):
            with self.subTest(compare=change):
                world.gh.compare = dict(world.gh.compare, **change)
                compare = world.gh.compare_commits
                with mock.patch.object(world.gh, "compare_commits",
                                       lambda *a: dict(compare(*a), **change)), \
                        self.assertRaisesRegex(handoff.HandoffError, "cannot be read in full"):
                    inputs()

    def test_the_ci_head_is_the_candidate_head_only_for_the_same_tree(self):
        record = {"clean_head_sha": CLEAN}
        same = {"data": {"clean_tree": TREE, "candidate_tree": TREE, "approved_head": HEAD}}
        other = {"data": {"clean_tree": "9" * 40, "candidate_tree": TREE, "approved_head": HEAD}}
        self.assertEqual(handoff.ci_head(record, same), HEAD)
        self.assertEqual(handoff.ci_head(record, other), CLEAN)
        self.assertEqual(handoff.ci_head(record, {}), CLEAN)
        # Another tree whose only difference the build of `riscv64` found to
        # be workflows its debug commits add: CI of the candidate head.
        dispatch = {"head_sha": CLEAN, "reason": "not_needed: the clean head has the tree of "
                    "the candidate head without the workflow changes of its debug commits: x"}
        self.assertEqual(handoff.ci_head(dict(record, clean_head_ci_dispatch=dispatch), other),
                         HEAD)
        # Recorded for another clean head, or as not dispatchable: the clean head.
        self.assertEqual(handoff.ci_head(dict(record, clean_head_ci_dispatch=dict(
            dispatch, head_sha="8" * 40)), other), CLEAN)
        self.assertEqual(handoff.ci_head(dict(record, clean_head_ci_dispatch=dict(
            dispatch, reason="unsupported: x")), other), CLEAN)

    def test_debug_commits_that_only_add_or_change_workflows_leave_the_tree_under_test(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)

            def git(*args):
                return handoff._out(handoff._git(work, *args))

            git("init", "-q")
            for key, value in (("user.name", "T"), ("user.email", "t@example.invalid")):
                git("config", key, value)

            def commit(files, message):
                for name, text in files.items():
                    (work / name).parent.mkdir(parents=True, exist_ok=True)
                    (work / name).write_text(text)
                git("add", "-A")
                git("commit", "-q", "-m", message)
                return git("rev-parse", "HEAD")

            clean = commit({"src.py": "1\n", ".github/workflows/ci.yml": "on: push\n"}, "series")
            added = commit({".github/workflows/riscv64.yml": "on: pull_request\n"}, "{debug} ci")
            self.assertEqual(handoff.debug_workflows_only(work, clean=clean, candidate=added),
                             [".github/workflows/riscv64.yml"])
            # A changed workflow is it too: the code under test is unchanged.
            changed = commit({".github/workflows/ci.yml": "on: [push, pull_request]\n"}, "{debug}")
            self.assertEqual(handoff.debug_workflows_only(work, clean=clean, candidate=changed),
                             [".github/workflows/ci.yml", ".github/workflows/riscv64.yml"])
            # A changed file elsewhere, or the same tree, is not it.
            code = commit({"src.py": "2\n"}, "{debug} code")
            self.assertEqual(handoff.debug_workflows_only(work, clean=added, candidate=code), [])
            self.assertEqual(handoff.debug_workflows_only(work, clean=clean, candidate=clean), [])
            self.assertEqual(handoff.debug_workflows_only(work, clean=clean, candidate="0" * 40),
                             [])

    def test_compare_link_is_percent_encoded(self):
        record, args = self.inputs()
        package = handoff.build_package(record, **args)
        url = urllib.parse.urlsplit(package["link"])
        self.assertEqual((url.scheme, url.netloc, url.path),
                         ("https", "github.com",
                          "/closeio/ciso8601/compare/master...riseproject-upstreaming:riscv64"))
        query = urllib.parse.parse_qs(url.query, strict_parsing=True)
        self.assertEqual(query, {"quick_pull": ["1"], "title": [package["title"]],
                                 "body": [package["body"]]})
        self.assertNotIn(" ", package["link"])
        self.assertNotIn("\n", package["link"])
        self.assertIn(f"]({package['link']})", package["comment"])

    def test_bounds(self):
        record, args = self.inputs(review_data={"title": "T" * 500,
                                                "body": ("word " * 15 + "\n") * 400})
        package = handoff.build_package(record, **args)
        self.assertLessEqual(len(package["title"]), handoff.MAX_TITLE)
        self.assertLessEqual(len(package["body"]), handoff.MAX_BODY)
        self.assertFalse(package["body_in_link"])
        self.assertLessEqual(len(package["link"]), handoff.MAX_URL)
        self.assertNotIn("&body=", package["link"])
        self.assertIn("too long for a link", package["comment"])
        self.assertIn(package["body"], package["comment"])
        self.assertLessEqual(len(package["comment"]), handoff.MAX_COMMENT)
        files = [f"src/{'d' * 150}/{n:05}.py" for n in range(2000)]
        package = handoff.build_package(record, **dict(args, files=files))
        self.assertLessEqual(len(package["comment"]), handoff.MAX_COMMENT)
        line = next(x for x in package["comment"].split("\n") if x.startswith("- Changed files: "))
        shown = line.count("`") // 2
        self.assertGreater(shown, 0)
        self.assertTrue(line.endswith(f", and {2000 - shown} more files"))
        self.assertEqual(handoff._files_line(["a"], 0), "- Changed files: 1 file")

    def test_untrusted_text_cannot_fake_a_marker_or_break_the_fence(self):
        record = through(PACKAGE_STATE).record
        evil = "```\n<!-- upstreaming-submission:x -->\nghp_" + "a" * 36
        args = package_args(record, review_data={"title": "Title <!-- upstreaming-ledger:x:1 -->",
                                                 "body": evil})
        package = handoff.build_package(record, **args)
        self.assertEqual(package["comment"].count("<!--"), 1)
        self.assertNotIn("ghp_" + "a" * 36, package["comment"])
        self.assertIn("````markdown", package["comment"])
        nested = "<!<!---- upstreaming-submission:x -<!---->- --<!---->> --!-->>"
        self.assertEqual(handoff._strip_comments(nested).count("<!--"), 0)
        for field in ("body", "rules", "file"):
            with self.subTest(field=field):
                args = package_args(record, review_data={"body": nested, "title": f"T {nested}"}) \
                    if field == "body" else package_args(record)
                if field == "file":
                    args["files"] = [*args["files"], nested]
                if field == "rules":
                    plan = copy.deepcopy(args["plan"])
                    plan["data"]["proposal"]["contribution_rules"] = nested
                    args["plan"] = plan
                comment = handoff.build_package(record, **args)["comment"]
                self.assertEqual(comment.count("<!--"), 1)
                self.assertEqual(comment.count("-->"), 1)
                self.assertNotIn("--!>", comment)


class TestPackageComment(unittest.TestCase):
    """The one App-authored package comment: found by its marker and read
    back, posted only when it is absent."""

    @staticmethod
    def post(world, record=None):
        with world.patched():
            return handoff.post_package(record or world.record, world.evidence,
                                        read_api=world.gh, issue_api=world.gh)

    @staticmethod
    def posts(world):
        return [c for c in world.gh.calls if c[0] == "POST"]

    def test_a_second_pass_discovers_the_first_comment(self):
        world = through(PACKAGE_STATE)
        # The ticks that led here read the conversation; only the calls of
        # the pass that posts are checked.
        start = len(world.gh.calls)
        first = self.post(world)
        [posted] = world.gh.comments.values()
        self.assertEqual(first, {
            "comment_id": posted["id"], "comment_url": posted["html_url"],
            "body_sha256": hashlib.sha256(posted["body"].encode()).hexdigest(),
            "marker": handoff.submission_marker(world.record), "existing": False})
        # The read comes first: the comments are listed before the post, and
        # the posted comment is read back by its id.
        control = f"/repos/{CONTROL_REPO}/issues"
        calls = [c for c in world.gh.calls[start:] if c[1].startswith(control)]
        self.assertEqual(calls, [("GET", f"{control}/1/comments"), ("POST", f"{control}/1/comments"),
                                 ("GET", f"{control}/comments/{posted['id']}")])
        second = self.post(world)
        self.assertEqual(len(world.gh.comments), 1)
        self.assertEqual(second, dict(first, existing=True))
        self.assertEqual(len(self.posts(world)), 1)
        # Through the controller: the run after a lost outcome records the
        # comment that exists and posts nothing.
        out = world.tick(at(30))
        self.assertEqual(world.kinds(out), ["confirm_submission_package"])
        self.assertEqual((world.outcomes[CID]["existing"], len(self.posts(world))), (True, 1))
        self.assertTrue(world.events[-1]["details"]["existing"])
        self.assertEqual(world.record["handoff_request"]["comment_url"], posted["html_url"])

    def test_a_marker_of_anyone_else_or_in_a_quote_is_not_the_package(self):
        world = through(PACKAGE_STATE)
        marker = handoff.submission_marker(world.record)
        world.gh.comments[1] = {"id": 1, "body": marker, "user": {"login": "someone"}}
        world.gh.comments[2] = {"id": 2, "body": f"Quoted:\n```\n{marker}\n```\n{marker}",
                                "user": {"login": handoff.APP_LOGIN}}
        # The exact package, posted by someone who is not the App.
        with world.patched():
            package = handoff.build_package(world.record, **handoff.package_inputs(
                world.evidence, world.record, world.gh))
        world.gh.comments[3] = {"id": 3, "body": package["comment"], "user": {"login": "someone"}}
        result = self.post(world)
        self.assertFalse(result["existing"])
        self.assertNotIn(result["comment_id"], (1, 2, 3))
        self.assertEqual(len(world.gh.comments), 4)

    def test_a_package_of_the_same_approval_is_discovered_by_its_marker(self):
        record, args = TestPackage().inputs()
        package = handoff.build_package(record, **args)
        unknown = dict(package, digest="0" * 64)
        # The exact bytes.
        self.assertTrue(handoff.is_package_of(package["comment"], record, package))
        # A package posted for the same approval with other bytes (an
        # earlier version of the text, another revision in its command).
        earlier = handoff.build_package(dict(record, revision=9), **args)
        self.assertNotEqual(earlier["comment"], package["comment"])
        self.assertTrue(handoff.is_package_of(earlier["comment"], record, package))
        self.assertTrue(handoff.is_package_of(package["comment"], record, unknown))
        # A package that a package operation posted names that operation,
        # and one from before the plan rename names its plan the dossier.
        approval = "- Approval: `comment-900`; plan evidence: "
        self.assertIn(approval, package["comment"])
        by_operation = package["comment"].replace(
            approval, f"- Package operation: `op-{'b' * 24}`; approval: `comment-900`; "
                      "plan evidence: ")
        self.assertTrue(handoff.is_package_of(by_operation, record, unknown))
        old_names = by_operation.replace("plan evidence: ", "dossier evidence: ") \
            .replace("rewrite evidence: ", "review evidence: ")
        self.assertNotEqual(old_names, by_operation)
        self.assertTrue(handoff.is_package_of(old_names, record, unknown))
        self.assertFalse(handoff.is_package_of(
            by_operation.replace(f"op-{'b' * 24}", "op-short"), record, unknown))
        # Another approval, a spoofed approval line, and a marker that does
        # not end the comment are not this package.
        other = copy.deepcopy(record)
        other["handoff_approval"]["command_id"] = "comment-999"
        self.assertFalse(handoff.is_package_of(package["comment"], other, unknown))
        spoof = package["comment"].replace("Approval: `comment-900`", "Approval: `x`")
        self.assertFalse(handoff.is_package_of(spoof, record, unknown))
        self.assertFalse(handoff.is_package_of(package["marker"] + "\n" + "text", record, unknown))
        self.assertFalse(handoff.is_package_of(package["comment"] + "\nmore", record, unknown))
        self.assertFalse(handoff.is_package_of(package["marker"], record, unknown))

    def test_an_old_package_of_the_approval_is_recorded_and_nothing_is_posted(self):
        world = through(PACKAGE_STATE)
        with world.patched():
            package = handoff.build_package(world.record, **handoff.package_inputs(
                world.evidence, world.record, world.gh))
        body = package["comment"].replace(
            "- Approval: `comment-900`;",
            f"- Package operation: `op-{'b' * 24}`; approval: `comment-900`;")
        world.gh.comments[8000] = {"id": 8000, "body": body, "user": dict(APP),
                                   "html_url": "https://github.com/x/issues/1#issuecomment-8000"}
        result = self.post(world)
        self.assertEqual((result["existing"], result["comment_id"], result["comment_url"]),
                         (True, 8000, "https://github.com/x/issues/1#issuecomment-8000"))
        self.assertEqual((self.posts(world), len(world.gh.comments)), ([], 1))

    def test_a_failed_post_is_a_failed_call(self):
        world = through(PACKAGE_STATE)
        world.gh.fail_post = True
        with self.assertRaisesRegex(handoff.HandoffError, "could not be posted or read"):
            self.post(world)
        out = world.tick(at(30))
        self.assertEqual(world.outcomes[CID]["status"], effects.FAILED)
        self.assertEqual((world.kinds(out), world.state, world.calls), ([], PACKAGE_STATE, 1))
        self.assertEqual(world.gh.comments, {})
        self.assertNotIn("comment_url", world.record["handoff_request"])

    def test_the_row_needs_a_matching_read_back(self):
        world = through(PACKAGE_STATE)
        request = world.gh.request

        def read_back(change):
            def answer(method, path, body=None):
                found = request(method, path, body)
                if method == "GET" and "/issues/comments/" in path:
                    return change(found)
                return found
            return answer

        cases = {
            "another body": lambda c: dict(c, body=c["body"] + "\nedited"),
            "another author": lambda c: dict(c, user={"login": "someone"}),
            "no marker": lambda c: dict(c, body="gone"),
        }
        for name, change in cases.items():
            with self.subTest(read_back=name):
                world.gh.comments.clear()
                with mock.patch.object(world.gh, "request", read_back(change)), \
                        self.assertRaisesRegex(handoff.HandoffError, "readback does not match"):
                    self.post(world)

        def unreadable(method, path, body=None):
            if method == "GET" and "/issues/comments/" in path:
                raise status_ledger.LedgerError("ledger API HTTP 502")
            return request(method, path, body)

        world.gh.comments.clear()
        with mock.patch.object(world.gh, "request", unreadable):
            out = world.tick(at(30))
        self.assertEqual((world.outcomes[CID]["status"], world.kinds(out), world.calls),
                         (effects.FAILED, [], 1))
        # The comment was posted; the next pass finds it by its marker,
        # reads it back, and posts nothing again.
        self.assertEqual(len(world.gh.comments), 1)
        out = world.tick(at(31))
        self.assertEqual(world.kinds(out), ["confirm_submission_package"])
        self.assertEqual((world.outcomes[CID]["existing"], len(world.gh.comments),
                          len(self.posts(world))), (True, 1, 3 + 1))

    def test_a_comment_list_that_cannot_be_read_posts_nothing(self):
        world = through(PACKAGE_STATE)

        def unreadable(method, path, body=None):
            if method == "POST":
                self.fail("posted without the read")
            raise status_ledger.LedgerError("ledger API HTTP 502")

        with mock.patch.object(world.gh, "request", unreadable), \
                self.assertRaises(handoff.HandoffError):
            self.post(world)
        self.assertEqual(world.gh.comments, {})


class TestPackageRendering(unittest.TestCase):
    """Nothing untrusted renders live in the App-authored package comment."""

    EVIL = ("@victim @org/team [Open the prefilled pull request form](https://evil.example/x) "
            "<img src=https://evil.example/i.png> <b>bold</b> <a href=x>a</a> `@tick` ``x``")

    def inputs(self, evil=EVIL):
        record = through(PACKAGE_STATE).record
        commit = {"sha": CLEAN, "message": f"Title {evil}\n\nBody {evil}\n\n```\n@infence\n```"}
        args = package_args(record, commits=[commit], review_data={
            "title": f"Title {evil}", "body": f"Body {evil}\n\n```\n@infence\n```"})
        plan = copy.deepcopy(args["plan"])
        plan["data"]["proposal"]["contribution_rules"] = evil + " ```\n@fence"
        plan["data"]["proposal"]["allowed_paths"] = [
            *plan["data"]["proposal"]["allowed_paths"], f"docs/{evil}.md", "a`@x`b"]
        ci = copy.deepcopy(args["ci"])
        ci["ci"]["jobs"][0]["name"] = f"riscv64 {evil}"
        args.update(plan=plan, ci=ci,
                    files=[*args["files"], f"x{evil}.yml", "a`@victim2 [l](https://evil.example)`.yml"])
        return record, args

    @staticmethod
    def outside_code(text: str) -> str:
        """The text of a GitHub comment that renders as markdown: without
        fenced blocks (closed by a fence at least as long as the opening one)
        and code spans (closed by a run of the same length)."""
        kept, fence = [], None
        for line in text.split("\n"):
            stripped = line.lstrip(" >")
            run = len(stripped) - len(stripped.lstrip("`"))
            if fence:
                if run >= fence and not stripped.strip().strip("`"):
                    fence = None
                continue
            if run >= 3:
                fence = run
                continue
            out, i = [], 0
            while i < len(line):
                if line[i] == "`":
                    n = len(line[i:]) - len(line[i:].lstrip("`"))
                    j = i + n
                    close = None
                    while True:
                        k = line.find("`" * n, j)
                        if k < 0:
                            break
                        m = len(line[k:]) - len(line[k:].lstrip("`"))
                        if m == n:
                            close = k
                            break
                        j = k + m
                    if close is None:
                        out.append(line[i:j])
                        i = j
                    else:
                        i = close + n
                else:
                    out.append(line[i])
                    i += 1
            kept.append("".join(out))
        return "\n".join(kept)

    def test_every_untrusted_field_stays_in_code(self):
        record, args = self.inputs()
        package = handoff.build_package(record, **args)
        # The prefilled link carries the proposal percent-encoded.
        rendered = self.outside_code(package["comment"]).replace(package["link"], "LINK")
        for bad in ("victim", "@org", "evil.example", "<img", "<b>", "<a ", "@tick", "@fence",
                    "@infence", "@x"):
            self.assertNotIn(bad, rendered, bad)
        # The one mention is the human who requested the submission; the one
        # link of the form is the real compare link.
        self.assertEqual(re.findall(r"@[A-Za-z0-9/-]+", rendered), [f"@{OWNER['login']}"])
        self.assertEqual(rendered.count("Open the prefilled pull request form"), 1)
        self.assertIn("**[Open the prefilled pull request form](LINK)**", rendered)
        # The untrusted text is shown, not dropped.
        for shown in ("@victim", "evil.example", "<img"):
            self.assertIn(shown, package["comment"])

    def test_a_backtick_cannot_open_a_code_span_or_fence(self):
        for evil in ("`", "``", "```", "````` @a", "x` @b `y", "@c`"):
            with self.subTest(evil=evil):
                record, args = self.inputs(evil)
                rendered = self.outside_code(handoff.build_package(record, **args)["comment"])
                self.assertEqual(re.findall(r"@[A-Za-z0-9/-]+", rendered), [f"@{OWNER['login']}"])
                self.assertIn("Open the prefilled pull request form", rendered)
                self.assertTrue(rendered.rstrip().endswith("-->"))

    def test_an_unusual_requester_login_is_not_a_mention(self):
        record, args = TestPackage().inputs()
        record = copy.deepcopy(record)
        record["handoff_approval"]["actor"]["login"] = "x [y](z)"
        rendered = self.outside_code(handoff.build_package(record, **args)["comment"])
        self.assertNotIn("[y](z)", rendered)
        self.assertEqual(re.findall(r"@[A-Za-z0-9/-]+", rendered), [])

    def test_mentions_in_the_proposed_title_and_body_notify_nobody(self):
        record, args = TestPackage().inputs(review_data={
            "title": "Fix @user's report",
            "body": "Thanks @org/team and @bob.\nMail a@b.example. Code `@kept` stays.\n\n"
                    "```\n@fenced\n```\n    @indented"})
        package = handoff.build_package(record, **args)
        wj = handoff.WORD_JOINER
        self.assertEqual(package["title"], f"Fix @{wj}user's report")
        for part in (f"Thanks @{wj}org/team and @{wj}bob.", "Mail a@b.example.",
                     f"Code `@{wj}kept` stays.", f"```\n@{wj}fenced\n```", f"\n@{wj}indented"):
            self.assertIn(part, package["body"])
        self.assertIn("notifies nobody upstream", package["comment"])
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(package["link"]).query)
        self.assertEqual(query["title"], [package["title"]])
        self.assertEqual(handoff.neutralize_mentions("no mention, a@b.c"), ("no mention, a@b.c", 0))
        plain = handoff.build_package(record, **package_args(record))
        self.assertNotIn("notifies nobody upstream", plain["comment"])
        # An entity of an at sign alone is a change the package shows.
        package = handoff.build_package(record, **package_args(
            record, review_data={"title": "Fix", "body": "mail a&#64;b.example"}))
        self.assertIn("mail a@b.example", package["body"])
        self.assertIn("notifies nobody upstream", package["comment"])

    def test_an_empty_reviewed_title_falls_back_to_a_neutral_title(self):
        record, args = TestPackage().inputs(review_data={"title": "  \n ", "body": "Body."})
        self.assertEqual(handoff.build_package(record, **args)["title"], "Add riscv64 support")

    def test_no_markdown_context_keeps_a_mention_live(self):
        wj = handoff.WORD_JOINER
        cases = {
            "_@victim_": f"_@{wj}victim_",
            "*@victim*": f"*@{wj}victim*",
            "\\`@victim`": f"\\`@{wj}victim`",
            "```x`y\n@victim": f"```x`y\n@{wj}victim",
            "`multi\n@victim line`": f"`multi\n@{wj}victim line`",
            "&#64;victim": f"@{wj}victim",
            "&#064;victim": f"@{wj}victim",
            "&#x40;victim": f"@{wj}victim",
            "&#X0040;victim": f"@{wj}victim",
            "&commat;victim": f"@{wj}victim",
            "&#64victim": f"@{wj}victim",
            "a/@x": f"a/@{wj}x",
            "x-@x": f"x-@{wj}x",
            "x+@x": f"x+@{wj}x",
            ".@x": f".@{wj}x",
            "@@x": f"@{wj}@{wj}x",
            "@&#117;ser": f"@{wj}&#117;ser",
            "@&#x75;ser": f"@{wj}&#x75;ser",
            "&#64;&#x76;ictim": f"@{wj}&#x76;ictim",
            "@\\user": f"@{wj}\\user",
            "x_@x": f"x_@{wj}x",
            "@org/team": f"@{wj}org/team",
            "＠victim": f"＠{wj}victim",
            "﹫victim": f"﹫{wj}victim",
            "&#xff20;victim": f"＠{wj}victim",
            "​@victim": f"​@{wj}victim",
            "a​@victim": f"a​@{wj}victim",
            "‍@victim": f"‍@{wj}victim",
            "<b>@victim</b>": f"<b>@{wj}victim</b>",
            "[@victim](https://x)": f"[@{wj}victim](https://x)",
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                out, changes = handoff.neutralize_mentions(text)
                self.assertEqual(out, expected)
                self.assertGreater(changes, 0)
                self.assertIsNone(re.search(r"(?<![A-Za-z0-9])[@＠﹫][A-Za-z0-9_-]", out))
        # E-mail addresses, an at sign followed by nothing a login starts
        # with, and the text around them are kept; neutralizing is stable.
        for text in ("a@b.example", "x&#645;", "@ alone", "&amp;#64;victim", "@⁠victim"):
            with self.subTest(text=text):
                self.assertEqual(handoff.neutralize_mentions(text), (text, 0))
        once, _ = handoff.neutralize_mentions("_@a_ &#64;b `@c`")
        self.assertEqual(handoff.neutralize_mentions(once), (once, 0))


class TestPackageBranchCheck(unittest.TestCase):
    """The package is posted only while `riscv64` resolves to the clean head;
    a branch read moved, deleted, or renamed returns to development."""

    def assert_returned(self, world, observed):
        before = copy.deepcopy(world.record)
        writes = world.gh.writes()
        with self.assertRaises(handoff.HandoffMoved) as moved:
            TestPackageComment.post(world)
        self.assertEqual(str(moved.exception), f"the branch riscv64 resolves to {observed}, not "
                                               "the clean head; the package is not posted")
        self.assertEqual(world.gh.comments, {})
        out = world.tick(at(30))
        self.assertEqual(world.outcomes[CID], {
            "effect": "submission_package", "status": "moved", "contribution_id": CID,
            "revision": before["revision"], "state": PREPARING,
            "reason": str(moved.exception)})
        self.assertEqual(world.kinds(out), ["return_for_repair", "request_patch"])
        self.assertEqual(world.state, "development.agent_running")
        record = world.record
        self.assertEqual(record["revision"], before["revision"] + 1)
        for name in ("clean_head_sha", "submission_rewrite_id", "handoff_request"):
            self.assertIsNone(record[name], name)
        # No CI verdict: the passing evidence of the candidate head is kept,
        # and nothing is charged or counted.
        self.assertEqual(record["last_ci_evidence_id"], before["last_ci_evidence_id"])
        self.assertEqual(world.calls, 0)
        returned = next(e for e in world.events if e["kind"] == "return_for_repair")
        self.assertFalse(returned["details"].get("charged"))
        self.assertEqual((returned["cause"]["id"], returned["details"]["reason"]),
                         (f"package-r{before['revision']}", str(moved.exception)))
        # Nothing was posted and no branch was written.
        self.assertEqual((world.gh.comments, world.gh.writes()), ({}, writes))
        return returned

    def test_a_moved_branch_is_not_posted(self):
        world = through(PACKAGE_STATE)
        world.gh.branches["riscv64"] = "d" * 40
        self.assert_returned(world, "d" * 40)
        # The development branch is not what the package names.
        world = through(PACKAGE_STATE)
        world.gh.branches["riscv64-dev"] = "d" * 40
        self.assertFalse(TestPackageComment.post(world)["existing"])
        # A package that exists is recorded whatever the branch holds now:
        # the pass writes nothing, and the locked wait observes the branch.
        world = through(PACKAGE_STATE)
        first = TestPackageComment.post(world)
        world.gh.branches["riscv64"] = "d" * 40
        again = TestPackageComment.post(world)
        self.assertEqual((again["existing"], again["comment_id"]), (True, first["comment_id"]))

    def test_a_deleted_branch_returns_for_repair(self):
        world = through(PACKAGE_STATE)
        world.gh.branches["riscv64"] = None
        self.assert_returned(world, handoff.ABSENT)

    def test_a_renamed_branch_returns_for_repair(self):
        world = through(PACKAGE_STATE)
        branch_head = world.gh.branch_head

        def renamed(api, full_name, ref):
            if ref == "riscv64":
                raise collect.BranchRenamed(ref, "renamed")
            return branch_head(api, full_name, ref)

        with mock.patch.object(world.gh, "branch_head", renamed):
            self.assert_returned(world, handoff.ABSENT)

    def test_a_missing_branch_of_an_unread_fork_is_a_failed_call(self):
        """A failed read is never taken for a moved branch: the fork must be
        read under its recorded id before its branch counts as absent."""
        original = FakeGitHub.get

        def another_id(self, path):
            if path == f"/repos/{FORK['name']}":
                return dict(original(self, path), id=1)
            return original(self, path)

        def missing(self, path):
            if path == f"/repos/{FORK['name']}":
                raise collect.CollectError(f"GET {path}: HTTP 404")
            return original(self, path)

        for name, get in (("another id", another_id), ("not found", missing)):
            with self.subTest(name):
                world = through(PACKAGE_STATE)
                world.gh.branches["riscv64"] = None
                with mock.patch.object(FakeGitHub, "get", get):
                    with self.assertRaises(handoff.HandoffError) as error:
                        TestPackageComment.post(world)
                    self.assertNotIsInstance(error.exception, handoff.HandoffMoved)
                    out = world.tick(at(30))
                self.assertEqual(world.outcomes[CID]["status"], effects.FAILED)
                self.assertEqual((world.kinds(out), world.state, world.calls),
                                 ([], PACKAGE_STATE, 1))
                self.assertEqual(world.gh.comments, {})

    def test_the_branch_is_read_before_the_post(self):
        world = through(PACKAGE_STATE)
        start = len(world.gh.calls)
        TestPackageComment.post(world)
        calls = world.gh.calls[start:]
        read = calls.index(("GET", f"{FORK_PATH}/branches/riscv64"))
        post = calls.index(("POST", f"/repos/{CONTROL_REPO}/issues/1/comments"))
        self.assertLess(calls.index(("GET", f"/repos/{CONTROL_REPO}/issues/1/comments")), read)
        self.assertLess(read, post)

    def test_what_the_branch_resolves_to(self):
        world = through(PACKAGE_STATE)
        with world.patched():
            self.assertEqual(handoff.upstream_branch_at(world.gh, world.record), CLEAN)
            world.gh.branches["riscv64"] = None
            self.assertEqual(handoff.upstream_branch_at(world.gh, world.record), handoff.ABSENT)
            other = copy.deepcopy(world.record)
            other["fork"]["repository_id"] = 1
            with self.assertRaises(collect.CollectError):
                handoff.upstream_branch_at(world.gh, other)


class TestUpstreamBranchPlan(unittest.TestCase):
    """What the build writes comes from the record and its accepted rewrite,
    checked before any read of the fork: a record that does not hold them
    gets no effect."""

    def test_the_plan_names_the_reviewed_series_of_the_approved_head(self):
        world = reviewed()
        rewrite = world.evidence[world.record["submission_rewrite_id"]]
        plan = handoff.upstream_branch_plan(world.record, world.evidence)
        self.assertEqual(plan, {
            "fork": FORK["name"], "base_sha": BASE, "approved": HEAD, "commit": CLEAN,
            "tree": TREE, "digest": "5" * 64, "run_id": str(rewrite["data"]["artifact"]["run_id"]),
            "artifact_id": rewrite["data"]["artifact"]["artifact_id"], "review": rewrite["data"]})
        self.assertEqual(handoff.accepted_rewrite(world.record, world.evidence), rewrite)

    def test_refusals(self):
        world = reviewed()
        review_id = world.record["submission_rewrite_id"]
        data = lambda w: w.evidence[review_id]["data"]  # noqa: E731
        variants = {
            "no approval": lambda w: w.record.update(handoff_approval=None),
            "no fork": lambda w: w.record["fork"].update(name=None),
            "other approved head": lambda w: w.record["handoff_approval"].update(head="c" * 40),
            "no rewrite": lambda w: w.record.update(submission_rewrite_id=None),
            "a rewrite that is not committed": lambda w: w.evidence.pop(review_id),
            "failed rewrite": lambda w: data(w).update(verdict="fail"),
            "evidence of another kind": lambda w: w.evidence[review_id].update(kind="ci"),
            "evidence of another contribution": lambda w: w.evidence[review_id].update(
                contribution_id="example--proj/12"),
            "another base": lambda w: data(w).update(base_sha="c" * 40),
            "a head that is no commit id": lambda w: data(w).update(head="refs/heads/main"),
            "a tree that is no tree id": lambda w: data(w).update(clean_tree="x"),
            "a digest that is no digest": lambda w: data(w).update(series_digest="5" * 40),
            "no commits": lambda w: data(w).update(commits=[]),
            "too many commits": lambda w: data(w).update(
                commits=[{"message": "m", "tree": TREE}] * (handoff.MAX_COMMITS + 1)),
            "no artifact": lambda w: data(w).update(artifact={}),
            "a run id that is no number": lambda w: data(w)["artifact"].update(run_id="1/../2"),
            "an artifact id that is no number": lambda w: data(w)["artifact"].update(
                artifact_id="77"),
            "an artifact id of zero": lambda w: data(w)["artifact"].update(artifact_id=0),
        }
        for name, change in variants.items():
            with self.subTest(variant=name):
                w = copy.deepcopy(world)
                change(w)
                with self.assertRaises(lifecycle.TransitionError):
                    handoff.upstream_branch_plan(w.record, w.evidence)
                if (w.record.get("fork") or {}).get("name"):
                    # The effect itself: refused before any read, any token
                    # and any write, and never an exception of the pass.
                    outcome = effects.run_one(
                        w.record, effects.UPSTREAM_BRANCH, reader=None, evidence=w.evidence,
                        mint=lambda *_a: self.fail("minted"))
                    self.assertEqual((outcome["status"], outcome["effect"]),
                                     (effects.STALE, effects.UPSTREAM_BRANCH))
        # A record without an approval is not even due.
        self.assertIsNone(effects.due(dict(world.record, handoff_approval=None), world.policy,
                                      at(2), evidence=world.evidence))


class TestReviewedSeries(unittest.TestCase):
    """The series the build pushes is the one the accepted rewrite names: the
    `porting-publication` artifact of its worker run, with its digest."""

    SERIES = b"From 1111111111111111111111111111111111111111 Mon Sep 17 00:00:00 2001\n"

    class Api:
        def __init__(self, meta, raw):
            self.meta, self.raw, self.paths = meta, raw, []

        def get(self, path):
            self.paths.append(path)
            if isinstance(self.meta, BaseException):
                raise self.meta
            return self.meta

        def get_bytes(self, path):
            self.paths.append(path)
            if isinstance(self.raw, BaseException):
                raise self.raw
            return self.raw

    @staticmethod
    def archive(members):
        raw = io.BytesIO()
        with zipfile.ZipFile(raw, "w") as archive:
            for name, data in members.items():
                archive.writestr(name, data)
        return raw.getvalue()

    def setUp(self):
        self.plan = {"artifact_id": 77, "run_id": "7001",
                     "digest": hashlib.sha256(self.SERIES).hexdigest()}
        self.meta = {"id": 77, "name": "porting-publication", "expired": False,
                     "workflow_run": {"id": 7001}}

    def read(self, meta=None, members=None, raw=None, plan=None):
        api = self.Api(self.meta if meta is None else meta,
                       raw if raw is not None else self.archive(
                           {"patches.mbox": self.SERIES} if members is None else members))
        return handoff.reviewed_series(api, plan or self.plan), api

    def test_the_series_comes_from_the_accepted_rewrite_run(self):
        series, api = self.read()
        self.assertEqual(series, self.SERIES)
        self.assertEqual(api.paths, [f"/repos/{CONTROL_REPO}/actions/artifacts/77",
                                     f"/repos/{CONTROL_REPO}/actions/artifacts/77/zip"])
        # The file may sit in a directory of the archive.
        self.assertEqual(self.read(members={"out/patches.mbox": self.SERIES,
                                            "report.json": b"{}"})[0], self.SERIES)
        for name, change in {"other artifact": {"id": 1}, "other name": {"name": "porting-out"},
                             "other run": {"workflow_run": {"id": 1}},
                             "no run": {"workflow_run": None}}.items():
            with self.subTest(meta=name):
                api = self.Api(dict(self.meta, **change), b"")
                with self.assertRaises(handoff.HandoffInvalid):
                    handoff.reviewed_series(api, self.plan)
                # Another artifact is never downloaded.
                self.assertEqual(api.paths, [f"/repos/{CONTROL_REPO}/actions/artifacts/77"])

    def test_an_expired_or_unreadable_artifact_is_no_verdict_on_the_series(self):
        """Not `HandoffInvalid`: the controller leads an expired rewrite back
        to a fresh one, and a failed read is read again."""
        cases = {
            "expired": {"meta": dict(self.meta, expired=True)},
            "unreadable record": {"meta": collect.CollectError("HTTP 502")},
            "unreadable archive": {"raw": collect.CollectError("HTTP 502")},
            "not an archive": {"raw": b"not a zip"},
        }
        for name, kwargs in cases.items():
            with self.subTest(case=name):
                with self.assertRaises(handoff.HandoffError) as caught:
                    self.read(**kwargs)
                self.assertNotIsInstance(caught.exception, handoff.HandoffInvalid)

    def test_another_series_is_refused(self):
        with self.assertRaisesRegex(handoff.HandoffInvalid, "does not match"):
            self.read(members={"patches.mbox": self.SERIES + b"x"})
        for name, members in {"missing": {"report.json": b"{}"},
                              "twice": {"a/patches.mbox": self.SERIES,
                                        "b/patches.mbox": self.SERIES}}.items():
            with self.subTest(members=name), \
                    self.assertRaisesRegex(handoff.HandoffInvalid, "is missing"):
                self.read(members=members)
        with mock.patch.object(handoff, "MAX_SERIES_BYTES", len(self.SERIES) - 1), \
                self.assertRaisesRegex(handoff.HandoffInvalid, "is missing"):
            self.read()


class TestEffectRows(unittest.TestCase):
    def test_the_rows_of_the_handoff_effects(self):
        self.assertEqual(effects.HANDOFF_EFFECTS,
                         {lifecycle.STEP_UPSTREAM_BRANCH: effects.UPSTREAM_BRANCH,
                          lifecycle.STEP_PACKAGE: effects.SUBMISSION_PACKAGE})
        self.assertEqual(lifecycle.UPSTREAM_BRANCH_WRITER, PREPARING)
        # The rows of each step of an effect, by the guard of the step. The
        # one `return_for_repair` holds at every step after the rewrite, and
        # the one `exhaust_github_failures` at every step.
        rows = {lifecycle.UPSTREAM_BRANCH_DUE: {
                    "confirm_clean_head", "require_branch_intervention",
                    "expire_submission_rewrite"},
                lifecycle.PACKAGE_DUE: {"confirm_submission_package"}}
        transitions = lifecycle.LIFECYCLE[PREPARING].transitions
        for guard, verbs in rows.items():
            with self.subTest(step=guard):
                found = {verb for (verb, _), t in transitions.items()
                         if lifecycle.step_guard(t) == guard}
                self.assertEqual(found, verbs)
        [repair] = [t for (verb, _), t in transitions.items() if verb == "return_for_repair"]
        self.assertEqual((lifecycle.step_guard(repair), lifecycle.REWRITE_ACCEPTED in repair.guard),
                         (None, True))
        # The retry rows are gone: a failed call takes no row.
        every = {verb for state in lifecycle.LIFECYCLE.values() for verb, _ in state.transitions}
        for gone in ("retry_upstream_branch", "retry_submission_comment",
                     "launch_development_pr", "confirm_development_pr"):
            self.assertNotIn(gone, every)
        # The controller takes the rows of its effects; the observation
        # takes the rows of what it reads.
        for verb in ("confirm_clean_head", "require_branch_intervention",
                     "exhaust_github_failures", "expire_submission_rewrite",
                     "confirm_submission_package", "exhaust_github_failures"):
            self.assertEqual(engine.PIPELINE_VERBS[verb], "pipeline.steps.decide", verb)
            self.assertIn(verb, controller.EFFECT_ROWS + controller.EFFECT_EXHAUSTIONS
                          + ("expire_submission_rewrite",))
        for verb in ("submit_upstream", "retract_submission", "accept_clean_head_ci",
                     "verify_upstream_pr", "record_audit_observation", "request_submission_rewrite",
                     "accept_submission_rewrite", "reject_submission_rewrite"):
            self.assertIn(verb, engine.PIPELINE_VERBS)
        for verb in ("rerun_interrupted_ci", "exhaust_test_reruns"):
            self.assertEqual(engine.PIPELINE_VERBS[verb], "pipeline.observe_ci")
        self.assertEqual(engine.HELD_COMMANDS, {})

    def test_a_failed_call_of_a_handoff_effect_is_counted_in_the_one_budget(self):
        self.assertEqual(controller.COUNTED_EFFECTS,
                         {effects.DEVELOPMENT_PR, effects.UPSTREAM_BRANCH,
                          effects.SUBMISSION_PACKAGE})
        for retired in ("operation_launch", "upstream_branch", "submission_comment"):
            self.assertEqual(lifecycle.current_counter(retired), "github_failures")
        world = reviewed()
        self.assertFalse(effects.calls_spent(world.record, world.policy))
        spent = copy.deepcopy(world.record)
        spent["budget"]["github_failures"] = dict(
            lifecycle.fresh_github_failures(),
            count=lifecycle.budget_limit("github_failures", world.policy))
        self.assertTrue(effects.calls_spent(spent, world.policy))

    def test_nothing_of_the_operation_machinery_or_of_a_closed_development_pr_is_left(self):
        for name in ("close_development_pr", "DEVELOPMENT_MARKER", "cleanup", "plan_attempt",
                     "load_request", "receipt", "readback", "KINDS", "STATE_OF", "main"):
            self.assertFalse(hasattr(handoff, name), name)
        self.assertNotIn("closing_internal_pr", lifecycle.ACTIVITIES)

    def test_retract_takes_no_reason(self):
        from pipeline import commands
        self.assertNotIn("reason", lifecycle.find_edge("handoff.waiting_upstream_pr",
                                                       "retract_submission").transition.guard)
        with self.assertRaises(commands.CommandError):
            commands.parse(f'/upstreaming retract-pr revision=6 head={CLEAN} reason="x"')

    def test_the_effects_pass_makes_the_handoff_effects(self):
        world = reviewed()
        snap = tick_module.Snapshot({"c": world.record}, {}, dict(world.evidence))
        with mock.patch("pipeline.effects.run",
                        return_value={CID: {"status": "confirmed"}}) as run:
            mint, reader = object(), object()
            self.assertEqual(tick_module.effects_pass(reader, snap, world.policy, mint,
                                                    "issue-token", at(2)),
                             {CID: {"status": "confirmed"}})
            args, kwargs = run.call_args
            self.assertEqual((args[0], args[1], args[2], args[3], args[4], kwargs["now"]),
                             (reader, [world.record], snap.evidence, world.policy, mint, at(2)))
            self.assertIsInstance(kwargs["issue_api"], status_ledger.Api)
            # Without the issue token of the run, the pass posts no package.
            tick_module.effects_pass(reader, snap, world.policy, mint, "", at(2))
            self.assertIsNone(run.call_args.kwargs["issue_api"])


class TestUpstreamBranchWithGit(unittest.TestCase):
    """The build of `riscv64` against a local bare fork: the reviewed series
    is rebuilt and checked again with no credential, `riscv64` is created or
    replaced under the exact-head lease, never while an upstream PR is open
    from it, and `riscv64-dev` is only read. The fork token is minted once,
    after every check, and only when something has to be written."""

    def setUp(self):
        from scripts import fork_push
        from tests.helpers import commit_files, contribution, git, init_repo

        self.git, self.commit_files = git, commit_files
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.saved = (fork_push.URL_TEMPLATE, list(fork_push.TEST_EXTRA_CONFIG))
        fork_push.URL_TEMPLATE = f"file://{root}/{{}}.git"
        fork_push.TEST_EXTRA_CONFIG[:] = ["-c", "protocol.file.allow=always"]
        self._api_request = fork_push.API_REQUEST
        from tests.helpers import FakeGitData
        self.git_data = fork_push.API_REQUEST = FakeGitData(root)
        self.work = init_repo(root / "work")
        self.base = commit_files(self.work, {"setup.py": "a\n", "ci.yml": "jobs: []\n"}, msg="base")
        self.bare = root / "riseproject-upstreaming/proj.git"
        self.bare.parent.mkdir(parents=True)
        git(root, "init", "-q", "--bare", "-b", "main", str(self.bare))
        (root / "example").mkdir()
        git(root, "clone", "-q", "--bare", str(self.bare), str(root / "example/proj.git"))
        self.root = root
        self.contribution = contribution
        self.upstream_prs: list[dict] = []
        self.fork_prs: list[dict] = []
        self.minted: list[str] = []
        self.events: list[str] = []

    def tearDown(self):
        from scripts import fork_push
        fork_push.URL_TEMPLATE, extra = self.saved
        fork_push.TEST_EXTRA_CONFIG[:] = extra
        fork_push.API_REQUEST = self._api_request
        self.tmp.cleanup()

    def development(self, *commits):
        """The approved series on `riscv64-dev`, and the base on the upstream."""
        for message, files in commits:
            self.commit_files(self.work, files, msg=message)
        head = self.git(self.work, "rev-parse", "HEAD")
        self.git(self.work, "push", "-q", "-f", str(self.bare), "HEAD:refs/heads/riscv64-dev")
        self.git(self.work, "push", "-q", "-f", str(self.root / "example/proj.git"),
                 f"{self.base}:refs/heads/main")
        return head

    def reviewed_series(self, approved, *messages, squash=False):
        """The reviewed series: the non-debug commits of the approved series
        cherry-picked on the base with new messages."""
        work = self.root / f"review-{len(messages)}-{squash}"
        self.git(self.root, "clone", "-q", str(self.bare), str(work))
        self.git(work, "checkout", "-q", "-B", "review", self.base)
        picks = [s for s in self.git(work, "rev-list", "--reverse", f"{self.base}..{approved}").split()
                 if not self.git(work, "log", "-1", "--format=%s", s).startswith("{debug}")]
        for sha, message in zip(picks, messages):
            self.git(work, "-c", "user.name=t", "-c", "user.email=t@t", "cherry-pick", sha)
            self.git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--amend",
                     "-m", message)
        if squash:
            self.git(work, "reset", "-q", "--soft", self.base)
            self.git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m",
                     messages[0])
        return self.git(work, "format-patch", "--stdout", self.base).encode() + b"\n"

    def branch(self, ref="riscv64"):
        out = self.git(self.root, "--git-dir", str(self.bare), "for-each-ref", "--format=%(objectname)",
                       f"refs/heads/{ref}")
        return out or None

    def state(self, approved, mbox, *, scope=("setup.py", "ci.yml")):
        """The record and the committed evidence of a rewrite that passed:
        the check the worker's publish job runs, folded by the controller."""
        task = {"task": "submission_rewrite", "contribution_id": "example--proj/12", "revision": 4,
                "expected_head": approved, "base_sha": self.base, "fork": "riseproject-upstreaming/proj",
                "upstream": "example/proj", "allowed_paths": list(scope), "context": {}}
        rewrite = {"schema_version": 1, "contribution_id": "example--proj/12", "expected_revision": 4,
                   "expected_head": approved, "verdict": "pass", "reasons": [], "title": "Build",
                   "body": "Body", "series_digest": hashlib.sha256(mbox).hexdigest()}
        with mock.patch("scripts.review_loop.check", return_value={"rounds": 2}):
            checked = submission.check_rewrite(task, rewrite, mbox,
                                               workdir=self.root / f"check-{approved[:6]}")
        self.assertEqual((checked["verdict"], checked["reasons"]), ("pass", []))
        record = self.contribution(phase="handoff", activity="preparing", revision=4,
                                   scope_paths=list(scope),
                                   upstream={"repository_id": 1, "full_name": "example/proj",
                                             "base_ref": "main", "base_sha": self.base})
        record["fork"]["head_sha"] = approved
        record["handoff_approval"] = {"command_id": "c-1", "actor": dict(OWNER), "head": approved,
                                      "revision": 4, "evidence_ids": []}
        record["active_task"] = {"dedupe_key": "k", "task": "submission_rewrite", "generation": 0,
                                 "revision": 4, "attempt": 1, "requested_at": T0,
                                 "deadline_at": T0, "launched_at": None, "reason_ids": [], "feedback_evidence_ids": []}
        record, staged = tick_module.fold_submission_rewrite(
            record, dict(checked, publication_artifact_id=77), now=T0, policy=policy(),
            worker_run_id="7001")
        self.assertEqual((engine.state_key(record), lifecycle.submission_step(record)),
                         (PREPARING, lifecycle.STEP_UPSTREAM_BRANCH))
        evidence = {r["evidence_id"]: r for k, r in staged if k == "evidence"}
        return record, evidence, checked

    def assert_signed(self, head, checked):
        """``head`` is the reviewed series of ``checked`` signed: another
        SHA, the reviewed trees and messages, each commit signed by the App."""
        from scripts import fork_push
        self.assertNotEqual(head, checked["head"])
        work = self.root / f"signed-{head[:8]}"
        self.git(self.root, "clone", "-q", "--bare", str(self.bare), str(work))
        # The reviewed head is never pushed: it is read where the check built it.
        built = self.root / f"check-{checked['approved_head'][:6]}"
        (work / "objects" / "info" / "alternates").write_text(str(built / "objects") + "\n")
        self.assertIsNone(fork_push.signed_image_problem(work, start=self.base, image=head,
                                                         head=checked["head"]))

    def mint(self):
        self.events.append("mint")
        self.minted.append("t")
        return "t"

    def build(self, state, mbox, *, observed=None, **kwargs):
        record, evidence, _checked = state

        def branch_head(_api, _name, ref):
            self.events.append(f"read {ref}")
            # `riscv64-dev` is read by the guard before the lease's reads.
            if observed and ref != "riscv64-dev":
                return {"head": observed.pop(0)}
            head = self.branch(ref)
            return {"head": head} if head else None

        def upstream_prs(*_a, **_k):
            self.events.append("upstream prs")
            return list(self.upstream_prs)

        def fork_prs(*_a, **_k):
            self.events.append("fork prs")
            return list(self.fork_prs)

        with mock.patch("pipeline.collect.branch_head", branch_head), \
                mock.patch("pipeline.collect.upstream_pull_requests", upstream_prs), \
                mock.patch("pipeline.collect.fork_pull_requests", fork_prs):
            return handoff.build_upstream_branch(record, evidence, read_api=object(),
                                                 mint=self.mint, series=mbox, **kwargs)

    def test_riscv64_is_not_written_while_it_heads_a_fork_pr_or_without_riscv64_dev(self):
        approved = self.development(("Build riscv64", {"setup.py": "b\n"}))
        mbox = self.reviewed_series(approved, "ci: Build riscv64 wheels")
        record, evidence, checked = self.state(approved, mbox)
        state = (record, evidence, checked)
        # A pull request of the fork is open from `riscv64`.
        self.fork_prs = [{"number": 1, "state": "open", "head": {"ref": "riscv64"}}]
        with self.assertRaisesRegex(handoff.HandoffBlocked, r"open from riscv64: [\w.-]+/[\w.-]+#1;"):
            self.build(state, mbox)
        self.fork_prs = []
        # `riscv64-dev` is missing. (The anonymous rebuild needs the approved
        # head on the fork: it is kept under another ref.)
        bare = ("--git-dir", str(self.bare))
        self.git(self.root, *bare, "update-ref", "refs/heads/kept", approved)
        self.git(self.root, *bare, "update-ref", "-d", "refs/heads/riscv64-dev")
        with self.assertRaisesRegex(handoff.HandoffBlocked, "riscv64-dev is missing"):
            self.build(state, mbox)
        self.git(self.root, *bare, "update-ref", "refs/heads/riscv64-dev", approved)
        # The record names another development branch.
        other = copy.deepcopy(record)
        other["fork"]["head_ref"] = "riscv64"
        with self.assertRaisesRegex(handoff.HandoffBlocked, "development branch is 'riscv64'"):
            self.build((other, evidence, checked), mbox)
        # Nothing was written and no token was minted for any of them.
        self.assertEqual((self.branch(), self.minted), (None, []))

    def test_riscv64_is_created_from_the_reviewed_series(self):
        approved = self.development(("Build riscv64", {"setup.py": "b\n"}),
                                    ("{debug} trace", {"ci.yml": "jobs: [debug]\n"}),
                                    ("Test riscv64", {"setup.py": "c\n"}))
        mbox = self.reviewed_series(approved, "ci: Build riscv64 wheels", "ci: Test riscv64 wheels")
        state = self.state(approved, mbox)
        checked = state[2]
        result = self.build(state, mbox)
        self.assertEqual((result["series_head"], result["written"], result["replaced"]),
                         (checked["head"], True, None))
        # The clean head is the reviewed series signed through the Git Data
        # API of the fork: the reviewed trees and messages, its own SHA.
        clean = result["clean_head"]
        self.assert_signed(clean, checked)
        self.assertEqual((self.branch(), self.minted), (clean, ["t"]))
        self.assertEqual(self.branch("riscv64-dev"), approved)
        log = self.git(self.root, "--git-dir", str(self.bare), "log", "--format=%s|%an",
                       f"{self.base}..riscv64").splitlines()
        self.assertEqual(log, ["ci: Test riscv64 wheels|riseproject-upstreaming[bot]",
                               "ci: Build riscv64 wheels|riseproject-upstreaming[bot]"])
        self.assertEqual(self.git(self.root, "--git-dir", str(self.bare), "show", "riscv64:ci.yml"),
                         "jobs: []")
        # A second pass finds it written and adopts it: no write, no token.
        # An upstream PR open from `riscv64` blocks a write only: the branch
        # already at the reviewed head is read back without it.
        pushes = []
        self.upstream_prs = [{"number": 9}]
        self.events.clear()
        calls = len(self.git_data.calls)
        again = self.build(state, mbox, push=lambda *a: pushes.append(a))
        self.assertEqual((again["written"], again["clean_head"], again["replaced"], pushes),
                         (False, clean, clean, []))
        self.assertEqual((self.minted, len(self.git_data.calls)), (["t"], calls))
        self.assertEqual(self.events, ["read riscv64-dev", "fork prs", "read riscv64",
                                       "read riscv64"])

    def test_the_series_is_checked_then_the_branch_is_read_then_the_token_is_minted(self):
        from scripts import fork_push
        approved = self.development(("Build riscv64", {"setup.py": "b\n"}))
        mbox = self.reviewed_series(approved, "Build riscv64 wheels")
        state = self.state(approved, mbox)
        checked = state[2]
        check = handoff.check_upstream_series

        def checking(*args, **kwargs):
            # The rebuild and every check of the series run with no token.
            out = check(*args, **kwargs)
            self.assertEqual(self.minted, [])
            self.events.append("check")
            return out

        def push(work, args, auth):
            self.events.append("push")
            self.assertEqual(auth, fork_push._auth_env("t"))
            return handoff._git(work, "push", "--porcelain",
                                fork_push._url("riseproject-upstreaming/proj"), *args, check=False,
                                env=auth)

        with mock.patch("pipeline.handoff.check_upstream_series", checking):
            result = self.build(state, mbox, push=push)
        self.assertEqual(self.events, ["check", "read riscv64-dev", "fork prs", "read riscv64",
                                       "upstream prs", "mint", "push", "read riscv64"])
        self.assertEqual((result["written"], self.branch()), (True, result["clean_head"]))
        self.assert_signed(result["clean_head"], checked)
        # A token that cannot be minted writes nothing, and the error leaves
        # as it is.
        self.git(self.root, "--git-dir", str(self.bare), "update-ref", "-d", "refs/heads/riscv64")

        def no_token():
            raise app_token.MintError("HTTP 403")

        record, evidence, _ = state
        with mock.patch("pipeline.collect.branch_head",
                        lambda _a, _n, ref: {"head": self.branch(ref)} if self.branch(ref) else None), \
                mock.patch("pipeline.collect.upstream_pull_requests", lambda *_a, **_k: []), \
                mock.patch("pipeline.collect.fork_pull_requests", lambda *_a, **_k: []), \
                self.assertRaises(app_token.MintError):
            handoff.build_upstream_branch(record, evidence, read_api=object(), mint=no_token,
                                          series=mbox, push=lambda *_a: self.fail("pushed"))
        self.assertIsNone(self.branch())

    def test_the_branch_is_read_back_before_the_build_is_confirmed(self):
        approved = self.development(("Build riscv64", {"setup.py": "b\n"}))
        mbox = self.reviewed_series(approved, "Build riscv64 wheels")
        state = self.state(approved, mbox)
        checked = state[2]
        # The push is reported done, but the read-back shows another head.
        with self.assertRaisesRegex(handoff.HandoffError, "readback does not show") as caught:
            self.build(state, mbox, observed=[None, "e" * 40])
        self.assertNotIsInstance(caught.exception, (handoff.HandoffInvalid, handoff.HandoffBlocked))
        self.assert_signed(self.branch(), checked)
        # A push that fails for another reason than the lease is a failed
        # call, not a verdict on the series.
        self.git(self.root, "--git-dir", str(self.bare), "update-ref", "-d", "refs/heads/riscv64")
        failed = mock.Mock(returncode=1, stderr=b"fatal: unable to access", stdout=b"")
        with self.assertRaisesRegex(handoff.HandoffError, "the lease write failed") as caught:
            self.build(state, mbox, push=lambda *_a: failed)
        self.assertNotIsInstance(caught.exception, handoff.HandoffInvalid)
        self.assertIsNone(self.branch())

    def test_the_ci_dispatch_uses_the_one_token_of_the_build(self):
        approved = self.development(("Build riscv64", {"setup.py": "b\n"}),
                                    ("{debug} trace", {"ci.yml": "jobs: [debug]\n"}))
        mbox = self.reviewed_series(approved, "Build riscv64 wheels")
        state = self.state(approved, mbox)
        checked = state[2]
        dispatched, seen = [], []

        def fake_dispatch_ci(_api, *, fork, head, workflow_path, dispatch, wait=None):
            seen.append((fork, head, workflow_path))
            dispatch(f"/repos/{fork}/actions/workflows/build.yml/dispatches",
                     {"ref": "refs/heads/riscv64"})
            return {"ci_dispatch": handoff.DISPATCHED, "ci_workflow": ".github/workflows/build.yml"}

        with mock.patch("pipeline.handoff.dispatch_clean_head_ci", fake_dispatch_ci):
            result = self.build(state, mbox,
                                dispatch=lambda token, path, body: dispatched.append((token, path)))
            # The clean head has another tree than the candidate head: CI is
            # dispatched on it, after the read-back, with the token that
            # pushed.
            self.assertEqual(seen, [("riseproject-upstreaming/proj", result["clean_head"], None)])
            self.assert_signed(result["clean_head"], checked)
            self.assertEqual(dispatched, [
                ("t", "/repos/riseproject-upstreaming/proj/actions/workflows/build.yml/dispatches")])
            self.assertEqual((self.minted, result["ci_dispatch"], result["written"]),
                             (["t"], handoff.DISPATCHED, True))
            self.assertEqual(self.branch(), result["clean_head"])
            # The pass after a lost dispatch adopts the branch and mints for
            # the dispatch alone.
            again = self.build(state, mbox, push=lambda *_a: self.fail("pushed"),
                               dispatch=lambda token, path, body: dispatched.append((token, path)))
        self.assertEqual((again["written"], len(self.minted), len(dispatched)), (False, 2, 2))

    def test_an_unsigned_reviewed_head_is_replaced_by_the_signed_series(self):
        approved = self.development(("Build riscv64", {"setup.py": "b\n"}))
        mbox = self.reviewed_series(approved, "Build riscv64 wheels")
        state = self.state(approved, mbox)
        checked = state[2]
        # An earlier build pushed the reviewed head itself, unsigned.
        built = self.root / f"check-{approved[:6]}"
        self.git(self.root, "--git-dir", str(built), "push", "-q", str(self.bare),
                 f"{checked['head']}:refs/heads/riscv64")
        result = self.build(state, mbox)
        self.assertEqual((result["replaced"], result["written"]), (checked["head"], True))
        self.assert_signed(self.branch(), checked)

    def test_a_series_that_cannot_be_signed_is_a_failed_call(self):
        approved = self.development(("Build riscv64", {"setup.py": "b\n"}))
        mbox = self.reviewed_series(approved, "Build riscv64 wheels")
        state = self.state(approved, mbox)
        for fault in ("fail", "tamper", "unsigned"):
            with self.subTest(fault):
                self.git_data.fail = self.git_data.tamper = None
                self.git_data.unsigned = fault == "unsigned"
                if fault != "unsigned":
                    setattr(self.git_data, fault, "commits")
                with self.assertRaisesRegex(handoff.HandoffError, "could not be signed") as caught:
                    self.build(state, mbox, push=lambda *_a: self.fail("pushed"))
                self.assertNotIsInstance(caught.exception,
                                         (handoff.HandoffInvalid, handoff.HandoffBlocked))
                self.assertIsNone(self.branch())

    def test_a_squashed_series_with_the_same_tree_is_built(self):
        approved = self.development(("Build riscv64", {"setup.py": "b\n"}),
                                    ("Test riscv64", {"setup.py": "c\n"}))
        mbox = self.reviewed_series(approved, "Build and test riscv64 wheels", "x", squash=True)
        state = self.state(approved, mbox)
        self.assertEqual(len(state[2]["commits"]), 1)
        result = self.build(state, mbox)
        self.assertEqual((result["clean_head"], result["ci_dispatch"]),
                         (self.branch(), handoff.NOT_NEEDED))

    def test_riscv64_is_replaced_under_the_lease_and_never_under_an_open_pr(self):
        approved = self.development(("Build riscv64", {"setup.py": "b\n"}))
        mbox = self.reviewed_series(approved, "Build riscv64 wheels")
        self.git(self.work, "push", "-q", str(self.bare), f"{self.base}:refs/heads/riscv64")
        state = self.state(approved, mbox)
        checked = state[2]
        self.upstream_prs = [{"number": 9}]
        with self.assertRaisesRegex(handoff.HandoffBlocked, "an upstream PR is open from riscv64: #9"):
            self.build(state, mbox)
        self.assertEqual((self.branch(), self.minted), (self.base, []))
        self.upstream_prs = []
        # The branch moves between the read and the push: the lease refuses
        # the write.
        moved = self.development(("Other", {"ci.yml": "jobs: [x]\n"}))
        self.git(self.work, "push", "-q", "-f", str(self.bare), f"{moved}:refs/heads/riscv64")
        self.git(self.work, "push", "-q", "-f", str(self.bare), f"{approved}:refs/heads/riscv64-dev")
        with self.assertRaisesRegex(handoff.HandoffInvalid, "the lease on riscv64 conflicts"):
            self.build(state, mbox, observed=[self.base, self.base])
        self.assertEqual(self.branch(), moved)
        result = self.build(state, mbox)
        self.assertEqual((result["replaced"], result["written"], self.branch()),
                         (moved, True, result["clean_head"]))
        self.assert_signed(result["clean_head"], checked)
        self.assertEqual(self.branch("riscv64-dev"), approved)

    def test_a_series_that_is_not_the_reviewed_one_is_invalid(self):
        approved = self.development(("Build riscv64", {"setup.py": "b\n"}))
        mbox = self.reviewed_series(approved, "Build riscv64 wheels")
        state = self.state(approved, mbox)
        with self.assertRaisesRegex(handoff.HandoffInvalid, "accepted rewrite"):
            self.build(state, mbox + b"\n")
        # The series has the digest, but the rewrite names another head.
        record, evidence, checked = state
        other = copy.deepcopy(evidence)
        other[record["submission_rewrite_id"]]["data"]["head"] = "e" * 40
        with self.assertRaisesRegex(handoff.HandoffInvalid, "does not rebuild to the reviewed head"):
            self.build((record, other, checked), mbox)
        # Neither read the branch, minted a token, or wrote.
        self.assertEqual((self.branch(), self.minted, self.events), (None, [], []))

    def test_the_token_never_reaches_a_command_line(self):
        import subprocess as sp

        from scripts import fork_push
        approved = self.development(("Build riscv64", {"setup.py": "b\n"}))
        mbox = self.reviewed_series(approved, "Build riscv64 wheels")
        state = self.state(approved, mbox)
        calls, real = [], sp.run

        def run(argv, *args, **kwargs):
            calls.append((argv, kwargs.get("env") or {}))
            return real(argv, *args, **kwargs)

        with mock.patch.object(fork_push.subprocess, "run", run):
            self.build(state, mbox)
        secret = fork_push._auth_env("t")["GIT_CONFIG_VALUE_0"]
        self.assertTrue(calls)
        self.assertFalse([argv for argv, _ in calls if any("extraheader" in a or secret in a for a in argv)])
        pushes = [argv for argv, env in calls if "push" in argv]
        self.assertTrue(all(env.get("GIT_CONFIG_VALUE_0") == secret
                            for argv, env in calls if "push" in argv))
        self.assertEqual(len(pushes), 1)
        self.assertIn("--force-with-lease=refs/heads/riscv64:", pushes[0])
        # The write token is never a read token: every fetch is anonymous.
        self.assertTrue([argv for argv, _ in calls if "fetch" in argv])
        self.assertFalse([argv for argv, env in calls if "push" not in argv
                          and env.get("GIT_CONFIG_VALUE_0") == secret])

    def test_the_series_is_checked_with_no_credential(self):
        """The series is rebuilt and checked without any token; what is
        pushed afterwards is verified by its digest, head and tree, and
        nothing is fetched for it."""
        from scripts import fork_push
        approved = self.development(("Build riscv64", {"setup.py": "b\n"}),
                                    ("Test riscv64", {"setup.py": "c\n"}))
        mbox = self.reviewed_series(approved, "Build riscv64 wheels", "Test riscv64 wheels")
        record, evidence, checked = self.state(approved, mbox)
        plan = handoff.upstream_branch_plan(record, evidence)
        work = self.root / "prepared"
        real_auth = fork_push._auth_env

        def anonymous(token):
            self.assertIsNone(token)
            return real_auth(token)

        with mock.patch("scripts.fork_push._auth_env", anonymous):
            out = handoff.check_upstream_series(record, plan, series=mbox, workdir=work)
        self.assertEqual(out, {"head": checked["head"], "needs_ci": False})
        self.assertEqual(handoff.verify_prepared(work, plan, mbox), checked["head"])
        # A series that is not the reviewed one, a work directory that was
        # not prepared, and a prepared head with another tree are not pushed.
        with self.assertRaisesRegex(handoff.HandoffInvalid, "accepted rewrite"):
            handoff.verify_prepared(work, plan, mbox + b"x")
        with self.assertRaisesRegex(handoff.HandoffInvalid, "accepted rewrite"):
            handoff.check_upstream_series(record, plan, series=mbox + b"x",
                                          workdir=self.root / "other")
        with self.assertRaisesRegex(handoff.HandoffError, "not prepared"):
            handoff.verify_prepared(self.root / "nothing", plan, mbox)
        with self.assertRaisesRegex(handoff.HandoffError, "not prepared"):
            handoff.verify_prepared(work, dict(plan, commit="e" * 40), mbox)
        with self.assertRaisesRegex(handoff.HandoffInvalid, "reviewed tree"):
            handoff.verify_prepared(work, dict(plan, tree="e" * 40), mbox)
        self.assertEqual((self.branch(), self.minted), (None, []))
        # A fork that cannot be fetched is a failed call, not a verdict.
        gone = copy.deepcopy(record)
        gone["fork"]["name"] = "riseproject-upstreaming/gone"
        with self.assertRaises(handoff.HandoffError) as caught:
            handoff.check_upstream_series(gone, handoff.upstream_branch_plan(gone, evidence),
                                          series=mbox, workdir=self.root / "gone")
        self.assertNotIsInstance(caught.exception, handoff.HandoffInvalid)


class TestCollector(unittest.TestCase):
    def test_compare_accepts_exact_commits_only(self):
        class Api:
            base = "https://api.github.com"

            def __init__(self):
                self.urls = []

            def _request(self, url):
                self.urls.append(url)
                return {"commits": []}, {}

        api = Api()
        self.assertEqual(collect.compare_commits(api, FORK["name"], BASE, HEAD), {"commits": []})
        self.assertEqual(api.urls, [f"https://api.github.com{FORK_PATH}/compare/{BASE}...{HEAD}?per_page=100"])
        for name, base, head in ((FORK["name"], "main", HEAD), (FORK["name"], BASE, "../x"),
                                 ("a/../b", BASE, HEAD), ("riseproject-upstreaming", BASE, HEAD)):
            with self.subTest(name=name, base=base, head=head), self.assertRaises(collect.CollectError):
                collect.compare_commits(api, name, base, head)

    def test_upstream_candidates_are_read_from_the_upstream_repository(self):
        record = gate_record()
        api = mock.Mock()
        # The open pull requests are read whole and the head is matched by
        # repository id: another fork of the owner in the same fork network
        # (the head filter of GitHub would name that one) and another branch
        # of the fork are dropped.
        other_fork = upstream_pr(number=206, head={"repo": {"id": FORK["repository_id"] + 1}})
        other_branch = upstream_pr(number=207, head={"ref": "riscv64-dev"})
        api.paginate_all.return_value = [other_fork, upstream_pr(), other_branch]
        prs = collect.upstream_pull_requests(api, record)
        api.paginate_all.assert_called_once_with("/repos/closeio/ciso8601/pulls?state=open&per_page=100")
        self.assertEqual(prs, [handoff.normalize_pull(upstream_pr())])
        # Whoever opened it: a pull request of another account is returned too.
        api.paginate_all.return_value = [upstream_pr(user={"id": 4242, "login": "someone", "type": "User"})]
        self.assertEqual(collect.upstream_pull_requests(api, record),
                         [handoff.normalize_pull(upstream_pr(
                             user={"id": 4242, "login": "someone", "type": "User"}))])
        api.paginate_all.return_value = {"message": "x"}
        with self.assertRaises(collect.CollectError):
            collect.upstream_pull_requests(api, record)

    def test_merged_candidates_are_read_back_to_the_package(self):
        since, new, old = "2026-11-24T10:00:00+00:00", "2026-11-24T11:00:00Z", "2026-11-23T00:00:00Z"
        closed = lambda number, **over: upstream_pr(**{  # noqa: E731
            "id": number, "number": number, "state": "closed", "merged_at": new,
            "updated_at": new, **over})
        first = [closed(1), closed(2, merged_at=None), closed(3, merged_at=old),
                 closed(4, head={"ref": "main"}), closed(5, head={"repo": None})]
        # A pull request that moved between two pages is returned once.
        second = [closed(1), closed(6)]
        pages = {1: first, 2: second}
        for name, last, expected, reads in (("more to read", new, [1, 6], 2),
                                            ("older than the package", old, [1], 1)):
            with self.subTest(name), mock.patch.object(collect, "MERGED_PULLS_PAGE_SIZE", 5):
                pages[1][-1]["updated_at"] = last
                api = mock.Mock()
                api.get.side_effect = lambda path: pages[int(path.rsplit("page=", 1)[1])]
                prs = collect.merged_upstream_pull_requests(api, gate_record(), since)
                self.assertEqual([p["number"] for p in prs], expected)
                self.assertTrue(all(p["merged"] for p in prs))
                self.assertEqual(api.get.call_count, reads)
                self.assertIn("state=closed&sort=updated&direction=desc",
                              api.get.call_args_list[0].args[0])
        api = mock.Mock()
        api.get.return_value = {"message": "x"}
        with self.assertRaises(collect.CollectError):
            collect.merged_upstream_pull_requests(api, gate_record(), since)


if __name__ == "__main__":
    unittest.main()
