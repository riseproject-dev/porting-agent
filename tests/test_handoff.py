# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The submission of the live closeio--ciso8601/1 record.

`/upstreaming submit-upstream` on the migrated live record runs the whole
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
import copy
import hashlib
import io
import json
import os
import re
import tempfile
import unittest
import urllib.parse
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

import app_token
import capacity
import ci_rerun
import collect
import controller
import effects
import engine
import handoff
import lifecycle
import reconcile
import status_ledger
import submission
from common import CONTROL_REPO
from tests.helpers import OWNER, STRANGER, policy, refusal, steering_list, take
from tests.test_live_handoff_migration import (
    CI_EVIDENCE,
    CID,
    FIXTURES,
    FORK,
    HEAD,
    SUBMIT,
    comment,
    load,
    migrated,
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
BUILD_STATE = "handoff.building_upstream_branch"
PACKAGE_STATE = "handoff.preparing_submission"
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
        raise collect.CollectError(f"GET {path}: HTTP 404")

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
            return dict(copy.deepcopy(self.compare), commits=[
                {"sha": head, "commit": {"message": self.messages[head]}}])
        raise collect.CollectError("unknown head")

    def upstream_pull_requests(self, _api, record, ref="riscv64"):
        self.calls.append(("GET", f"/repos/{record['upstream']['full_name']}/pulls?state=open&"
                                  f"head=riseproject-upstreaming:{ref}&per_page=100"))
        return [handoff.normalize_pull(pr) for pr in self.upstream]

    def fork_pull_requests(self, _api, full_name, ref="riscv64"):
        self.calls.append(("GET", f"/repos/{full_name}/pulls?state=open&"
                                  f"head=riseproject-upstreaming:{ref}&per_page=100"))
        return copy.deepcopy(self.fork_prs)

    def ci_snapshot(self, _api, full_name, head):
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
        self.record = record or migrated()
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
        return {"clean_head": head, "replaced": observed, "written": observed != head, **ci}

    def patched(self):
        """The reads of the collector answered by the fake GitHub."""
        gh = self.gh
        stack = contextlib_stack(
            mock.patch("collect.branch_head", gh.branch_head),
            mock.patch("collect.compare_commits", gh.compare_commits),
            mock.patch("collect.ci_snapshot", gh.ci_snapshot),
            mock.patch("collect.upstream_pull_requests", gh.upstream_pull_requests),
            mock.patch("collect.fork_pull_requests", gh.fork_pull_requests),
            mock.patch("collect.development_review_feedback", return_value=None),
            mock.patch("collect.upstream_review_feedback", return_value=None),
            mock.patch("handoff.build_upstream_branch", self.build),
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
        snap = reconcile.Snapshot({"c": self.record}, dict(self.consumed), {},
                                  dict(self.evidence), self.audited())
        with self.patched():
            out = reconcile.tick(self.gh, snap, policy=self.policy, now=now,
                                 publications=list(publications), comments=list(comments),
                                 effect_outcomes=outcomes,
                                 pressure=capacity.Pressure(ok=True), task_runs=[])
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
        return engine.state_key(self.record)

    @property
    def calls(self):
        """The failed calls counted for the record (`budget.github_calls`)."""
        return int(self.record["budget"].get("github_calls", 0))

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
    return world.outcome(effects.HANDOFF_EFFECTS[world.state], effects.FAILED, reason=reason)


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
        self.assertEqual(world.state, "handoff.agent_running")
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
            "revision": 6, "state": BUILD_STATE, "clean_head": CLEAN, "written": True,
            "ci_dispatch": {"head_sha": CLEAN, "dispatched": False, "workflow": None,
                            "run_id": None,
                            "reason": "not_needed: the clean head has the tree of the candidate "
                                      "head"}})
        self.assertEqual(world.minted, [(effects.FORK_PERMISSIONS, ["ciso8601"])])
        self.assertEqual(world.kinds(out)[0], "confirm_clean_head")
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
        while world.state == "handoff.waiting_ci":
            out = world.tick(at(3))
        self.assertIn("accept_clean_head_ci", [e["kind"] for e in world.events])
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
            "revision": 6, "state": PACKAGE_STATE, "comment_id": posted["id"],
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
        self.assertIn("development PR #2, which stays open", posted["body"])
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
        self.assertEqual(world.state, "upstream_review.waiting_ci")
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
        self.assertEqual(world.state, "handoff.agent_running")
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
        for step, state in (("rewrite", "handoff.agent_running"),):
            with self.subTest(step=step):
                world = submitted()
                make = world.rewrite_outcome
                first = world.record["active_task"]["dedupe_key"]
                for outcome in ({"status": "rejected", "failure_class": "validation",
                                 "reason": "the review is malformed"},
                                {"verdict": "pass", "commits": []}):
                    out = world.tick(at(2), publications=[make(**outcome)])
                    self.assertEqual(world.kinds(out), ["allocate_task_retry"])
                    self.assertEqual(world.state, state)
                    self.assertNotEqual(world.record["active_task"]["dedupe_key"], first)
                    first = world.record["active_task"]["dedupe_key"]
                # Once `task_recovery` is spent, a human resumes a fresh rewrite.
                out = world.tick(at(3), publications=[make(verdict="maybe")])
                self.assertEqual(world.kinds(out), ["exhaust_recovery"])
                self.assertEqual((world.state, world.record["pending_human_action"]["kind"]),
                                 ("handoff.waiting_human", "task_failed"))
                revision = world.record["revision"]
                out = world.tick(at(4), comments=[comment(
                    f'/upstreaming resume revision={revision} reason="x"', cid=940)])
                self.assertEqual(world.kinds(out),
                                 ["resume_submission_review", "request_submission_rewrite"])
                self.assertEqual(world.state, "handoff.agent_running")

    def test_an_unreviewed_rewrite_is_relaunched_free_a_bounded_number_of_times(self):
        """No reviewer ran on the rewrite: the failure is the pipeline's, so
        nothing is charged (`task_recovery` stays), until its free relaunches
        are spent."""
        world = submitted()
        make = world.rewrite_outcome
        budget = dict(world.record["budget"])
        for used in range(3):
            first = world.record["active_task"]["dedupe_key"]
            out = world.tick(at(2), publications=[make(status="unreviewed", failure_class=None,
                                                       reason="no reviewer ran")])
            self.assertEqual(world.kinds(out), ["reallocate_after_pipeline_failure"])
            self.assertEqual(world.state, "handoff.agent_running")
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
        self.assertEqual(world.state, "handoff.agent_running")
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
                spent["budget"]["github_calls"] = lifecycle.budget_limit("github_calls",
                                                                         world.policy)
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
                "another state": dict(good, state=PACKAGE_STATE),
                "a failed call of another revision": dict(
                    good, status=effects.FAILED, revision=7, reason="HTTP 502"),
                "a return of another state": dict(good, status=effects.REPAIR,
                                                  state="handoff.waiting_ci"),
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
        self.assertEqual(world.state, "handoff.agent_running")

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
                         ("handoff.agent_running", None))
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
        self.assertEqual(world.state, "handoff.agent_running")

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
        self.assertEqual(world.kinds(out), ["resume_upstream_branch", "expire_submission_rewrite",
                                            "request_submission_rewrite"])
        self.assertEqual(world.state, "handoff.agent_running")
        self.assertIsNone(world.record["submission_rewrite_id"])
        self.assertEqual((world.gh.fork_writes(), world.minted), ([], []))


class TestFailedCalls(unittest.TestCase):
    """Each effect of the handoff: a pass in which a call failed takes no row
    and is counted in `github_calls`, the exhaustion names the budget in a
    human wait, and the resume starts that budget again."""

    CASES = ((BUILD_STATE, effects.UPSTREAM_BRANCH, "upstream_branch_failed",
              "exhaust_upstream_branch_retries", "resume_upstream_branch"),
             (PACKAGE_STATE, effects.SUBMISSION_PACKAGE, "submission_comment_failed",
              "exhaust_comment_retries", "resume_submission_preparation"))

    @staticmethod
    def fail(world, state, failing=True):
        """Make the call of the effect of ``state`` fail on the fake GitHub."""
        if state == BUILD_STATE:
            world.gh.push_failure = handoff.HandoffError("the lease write failed: HTTP 502") \
                if failing else None
        else:
            world.gh.fail_post = failing

    def test_failure_count_exhaustion_and_resume(self):
        limit = lifecycle.budget_limit("github_calls", policy())
        self.assertEqual(limit, 3)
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
                                     (effect, effects.FAILED, state, revision))
                    self.assertTrue(outcome["reason"].startswith("HandoffError: "),
                                    outcome["reason"])
                    self.assertEqual(out.report["effects"], [
                        {"contribution": CID, "effect": effect, "status": "failed",
                         "reason": outcome["reason"], "github_calls": failures, "folded": True}])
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
                        self.assertEqual(world.record["budget"],
                                         dict(before["budget"], github_calls=failures))
                    else:
                        self.assertEqual(world.kinds(out), [exhaust])
                self.assertEqual(world.state, "handoff.waiting_human")
                self.assertEqual((world.record["pending_human_action"]["kind"],
                                  world.record["pending_human_action"]["counter"]),
                                 (pending, "github_calls"))
                self.assertEqual(world.events[-1]["details"]["github_calls"], limit)
                self.assertIn({"contribution": CID,
                               "alert": f"github_calls is spent without a read-back: {exhaust}"},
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
                                 {"counter": "github_calls", "count": limit})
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
        self.assertEqual(world.kinds(out), ["exhaust_upstream_branch_retries"])

    def test_a_token_that_cannot_be_minted_fails_the_run_and_is_no_outcome(self):
        """A failed mint leaves the pass as it is: no outcome, no count, no
        row, nothing written, and no other token in its place."""
        world = reviewed()
        before = copy.deepcopy(world.record)
        world.mint_error = app_token.MintError("App token API HTTP 401")
        with self.assertRaises(app_token.MintError):
            world.effects(at(2))
        self.assertEqual((world.gh.fork_writes(), world.minted, world.record),
                         ([], [], before))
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
        self.assertEqual(world.kinds(out), ["resume_upstream_branch"])
        out = world.tick(at(4))
        self.assertEqual(world.kinds(out)[0], "confirm_clean_head")

    def test_a_pull_request_of_the_fork_from_riscv64_waits_for_a_human(self):
        world = reviewed()
        world.gh.fork_prs = [{"number": 1}]
        out = world.tick(at(2))
        self.assertEqual(world.outcomes[CID]["status"], effects.BLOCKED)
        self.assertIn("is open from riscv64: #1", world.outcomes[CID]["reason"])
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
        for world, state in ((submitted(), "handoff.agent_running"),):
            self.assertEqual(world.state, state)
            out = world.tick(at(1), comments=[comment("/upstreaming pause", cid=930)])
            self.assertEqual((world.kinds(out), world.state), (["pause"], "handoff.review_due"))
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


class TestSubmitWithoutAFreeSlot(unittest.TestCase):
    def test_the_approval_is_recorded_and_the_rewrite_waits_for_a_slot(self):
        busy = policy()
        busy["concurrency"] = dict(busy["concurrency"], coding_workers=0)
        world = World(p=busy)
        out = world.tick(at(0), comments=[comment(SUBMIT)])
        self.assertEqual(world.kinds(out), ["submit_upstream"])
        self.assertEqual(world.state, "handoff.review_due")
        self.assertEqual(world.record["handoff_approval"]["evidence_ids"], [CI_EVIDENCE, PLAN])
        # Nothing of the handoff is due before the rewrite is accepted.
        self.assertIsNone(effects.due(world.record, world.policy, at(1),
                                      evidence=world.evidence))
        self.assertEqual((out.report["requested_effects"], out.report["effects"]), ([], []))
        world.policy = policy()
        out = world.tick(at(1))
        self.assertEqual(world.kinds(out), ["request_submission_rewrite"])
        self.assertEqual(world.state, "handoff.agent_running")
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
        with mock.patch("provisioning.dispatch_problem", return_value="the job publish writes"):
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
