# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Fixtures shared by the upstreaming tests."""

from __future__ import annotations

import copy
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pipeline import collect, lifecycle
from pipeline.common import load_policy

# The list reads of ``conversation.read``: the comments and the timeline of
# the tracking issue and of each pull request, and the reviews and inline
# comments of each pull request, every page.
STEERING_LIST = re.compile(r"^/repos/[^/]+/[^/]+/(?:issues|pulls)/[0-9]+/"
                           r"(?:comments|reviews|timeline)"
                           r"\?per_page=100(?:&sort=created&direction=(?:asc|desc))?$")
# The description reads of ``conversation.read``: the issue or pull request.
DESCRIPTION = re.compile(r"^/repos/[^/]+/[^/]+/(?:issues|pulls)/[0-9]+$")


def steering_list(path: str) -> list | None:
    """``[]`` for a conversation list read (no human text by default),
    ``None`` for any other path."""
    return [] if STEERING_LIST.match(path) else None


def description(path: str) -> dict | None:
    """An issue or pull request without an id (nothing recorded) for a
    description read of ``conversation.read``, ``None`` for any other
    path."""
    return {} if DESCRIPTION.match(path) else None


class NoReadApi:
    """An API for a tick that reads nothing from GitHub but the (empty)
    steering lists of the task it allocates."""

    def __init__(self):
        self.calls: list[str] = []

    def paginate_all(self, path, **kwargs):
        if kwargs.get("report") is not None:
            kwargs["report"]["pages"] = 1
        return self.paginate(path)

    def paginate(self, path, **_kwargs):
        self.calls.append(path)
        found = steering_list(path)
        if found is None:
            raise collect.CollectError(f"GET {path}: not expected in this test")
        return found

    def get(self, path):
        found = description(path)
        if found is None:
            raise collect.CollectError(f"GET {path}: not expected in this test")
        return found


def committed_history(record: dict, policy_: dict | None = None) -> dict[str, dict]:
    """The committed ``work_history`` and ``task`` evidence of the record's
    requested task, by evidence id, recorded when the task was requested:
    what the tick that allocated it committed with it."""
    from pipeline import task_history
    from scripts import task_file
    aw = record["active_task"]
    history = task_history.build(record, aw, {}, policy=policy_ or policy(),
                                 now=aw["requested_at"])
    # The task file the same tick committed: the launch and the task run
    # recovery need its id only.
    task = {"schema_version": 1, "evidence_id": task_file.evidence_id(aw["dedupe_key"]),
            "contribution_id": record["contribution_id"], "kind": "task",
            "policy_version": "p", "collected_at": aw["requested_at"], "summary": "s",
            "data": {}}
    return {history["evidence_id"]: history, task["evidence_id"]: task}


NOW = "2026-11-18T12:00:00+00:00"
OWNER = {"id": 1001, "login": "owner"}
BACKUP = {"id": 1002, "login": "backup"}
STRANGER = {"id": 9999, "login": "stranger"}
SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_C = "c" * 40


def holding_task(record: dict, task: str = "development_repair") -> tuple[dict, dict]:
    """``record`` holding a requested task of ``task`` at its generation and
    revision, and the task identity a publication of that task names
    (``lifecycle.publication_check``'s ``expected_generation`` and
    ``task_key``)."""
    from pipeline import tasks
    generation = int(record.get("generation", 0))
    key = tasks.task_key(record["contribution_id"], generation, record["revision"], task)
    held = dict(record, active_task={
        "dedupe_key": key, "task": task, "revision": record["revision"],
        "generation": generation, "attempt": 1, "requested_at": NOW,
        "deadline_at": "2026-11-19T12:00:00+00:00", "launched_at": None,
        "reason_ids": [], "feedback_evidence_ids": []})
    return held, {"expected_generation": generation, "task_key": key}


def result_missing(*keys: str) -> dict[str, dict]:
    """The readings of the completed runs of the tasks ``keys``
    (``collect.worker_run_result``): each run ended without a publication
    artifact, so its task has no usable Result."""
    return {key: {"run_id": "4242", "status": "completed", "conclusion": "success",
                  "ended_at": "2026-01-01T00:00:00Z", "publication": False}
            for key in keys}


def ended_without_result(*keys: str) -> tuple[list[dict], dict[str, dict]]:
    """The run listing and readings (``task_runs``, ``run_readings`` of a
    tick) of the tasks ``keys`` whose run completed without a Result."""
    runs = [{"id": str(4242 + i), "name": key, "status": "completed", "conclusion": "success",
             "workflow": "worker.lock.yml", "created_at": "2026-01-01T00:00:00Z"}
            for i, key in enumerate(keys)]
    return runs, {key: {"result": dict(result_missing(key)[key], run_id=run["id"]),
                        "failure": None} for key, run in zip(keys, runs)}


def policy(**over):
    p = load_policy()
    p = copy.deepcopy(p)
    p["command_authority"]["actor_ids"] = [OWNER["id"], BACKUP["id"]]
    p.update(over)
    return p


def provisions(outcome: dict | None) -> dict[str, dict]:
    """The outcomes of a provisioning pass, by contribution, that holds
    ``outcome`` only."""
    return {} if outcome is None else {outcome["contribution_id"]: outcome}


def act(provision: dict | None = None, effects: dict | None = None):
    """The ``act`` of a tick whose remote effects had these outcomes, by
    contribution."""
    return lambda _records, _evidence: (dict(provision or {}), dict(effects or {}))


def remote_effects(api, records, policy, mint, *, now=None, evidence=None, others=()):
    """What ``tick.remote_effects`` makes for ``records``: the outcomes of
    the provisioning and of the effects. ``api`` answers every read, those
    of the status of the issue included."""
    from datetime import datetime, timezone
    from pathlib import Path

    from pipeline import tick
    from pipeline.options import TickOptions

    snap = tick.Snapshot({}, {}, dict(evidence or {}), {}, Path("."))
    t = tick.Tick(options=TickOptions(), policy=policy, root=Path("."),
                  now=now or datetime(2026, 11, 23, 9, 0, tzinfo=timezone.utc), dry_run=False,
                  snapshots={}, api=api, mint=mint)
    api.token, api.forget = "issue-token", lambda: None
    return tick.remote_effects(t, api, snap, list(others), {})(list(records), snap.evidence)


def no_allocation():
    """While it is entered, a tick allocates no task: everything else it
    decides is unchanged."""
    from unittest import mock
    return mock.patch("pipeline.steps.decide.allocate")


def contribution(phase="development", **over):
    rec = lifecycle.new_contribution(
        contribution_id="example--proj/12", project_id="example--proj",
        issue={"id": 5000, "number": 12,
               "url": "https://github.com/riseproject-dev/porting-agent/issues/12",
               "description": "Upstream: example/proj", "description_digest": "d" * 64},
        upstream="example/proj", distributions=["proj"],
        base_ref="main", policy_id="test", now=NOW)
    rec.update({
        "phase": phase,
        # A development record defaults to the state of the table that
        # observes its published head.
        **({"activity": "waiting_ci"} if phase == "development" else {}),
        "owners": {"primary": OWNER, "backup": BACKUP, "submitter": None, "handoff_reviewer": None},
        "admission_class": "configuration_integration",
        "upstream": {"repository_id": 1, "full_name": "example/proj", "base_ref": "main",
                     "base_sha": SHA_C},
        "fork": {"repository_id": 2, "name": "riseproject-upstreaming/proj", "head_ref": "riscv64-dev",                  "head_sha": SHA_A, "pr_number": 1},
        # A record past planning holds its verified plan and admitted scope
        # (the invariant `plan` of its states).
        **({"plan_evidence_id": "plan-1", "scope_paths": ["a"]}
           if phase not in ("queued", "planning") else {}),
        # A record of a merged contribution holds its merge (the invariant
        # `merge` of its states).
        **({"merge": {"merge_sha": SHA_C, "merged_at": NOW, "target_ref": "main",
                      "evidence_id": "merge-1"}}
           if phase in ("release_wait", "released") else {}),
    })
    rec.update(over)
    return rec


def awaiting_submission(**over):
    """A record in ``handoff.awaiting_submission`` as the table enters it."""
    rec = contribution(phase="handoff", activity="awaiting_submission",
                       last_ci_evidence_id="ci-2-7-1")
    rec.update({
        "handoff_request": {"command_id": "observation-ci-2-7-1", "head": rec["fork"]["head_sha"],
                            "revision": rec["revision"]},
        "pending_human_action": {"kind": "submit_upstream", "requested_at": NOW,
                                 "reminded_at": None, "escalated_at": None, "counter": None},
    })
    rec.update(over)
    return rec


def comment(body, actor=OWNER, cid=1):
    return {"id": cid, "body": body, "user": dict(actor)}


def git(repo: Path, *args: str, env_extra=None) -> str:
    env = dict(os.environ, GIT_AUTHOR_NAME="T", GIT_AUTHOR_EMAIL="t@example.com",
               GIT_COMMITTER_NAME="T", GIT_COMMITTER_EMAIL="t@example.com",
               GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    env.update(env_extra or {})
    return subprocess.run(["git", "-C", str(repo), "-c", "core.hooksPath=/dev/null", *args],
                          check=True, capture_output=True, text=True, env=env).stdout.strip()


def init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q", "-b", "main")
    return path


def commit_files(repo: Path, files: dict[str, str | None], msg="c", mode=None) -> str:
    for rel, content in files.items():
        p = repo / rel
        if content is None:
            git(repo, "rm", "-q", rel)
            continue
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
        if mode:
            p.chmod(mode)
        git(repo, "add", rel)
    git(repo, "commit", "-q", "--allow-empty", "-m", msg)
    return git(repo, "rev-parse", "HEAD")


@dataclass
class Taken:
    """What a test reads of a row it took or that was refused: the record
    (the same record when refused), whether it was applied, the reason of a
    refusal, the event, the verb, and the refusal itself."""

    record: dict
    accepted: bool
    reason: str | None
    event: dict | None
    verb: str | None
    charged: tuple = ()
    restarted: dict | None = None
    refused: Any = None


def taken(record: dict, outcome) -> Taken:
    """The test view of an outcome of the engine or of a command."""
    from pipeline import engine
    from pipeline.steps import decide as controller

    if isinstance(outcome, engine.Applied):
        return Taken(outcome.record, True, None, outcome.event, outcome.verb, outcome.charged,
                     outcome.restarted)
    if isinstance(outcome, controller.Rejected):
        return Taken(record, False, outcome.reason, None, None, refused=outcome)
    verb = outcome.verb if isinstance(outcome, engine.Refused) else None
    return Taken(record, False, outcome.detail, None, verb, refused=outcome)


def take(record: dict, verb: str, **kwargs) -> Taken:
    """``engine.try_apply_transition``, read as a test reads it."""
    from pipeline import engine

    return taken(record, engine.try_apply_transition(record, verb, **kwargs))


def refusal(record: dict, verb: str, **kwargs) -> str | None:
    """Why the guards of ``verb`` do not hold, or ``None`` (the effects,
    and the values they need, are not evaluated)."""
    from pipeline import engine

    found = engine.row_admitted(record, verb, **kwargs)
    return found.detail if found else None


def command(record: dict, cmd, *, command_id: str = "c", **kwargs) -> Taken:
    """``engine.try_apply_command``, read as a test reads it."""
    from pipeline import engine

    return taken(record, engine.try_apply_command(record, cmd, cause_id=command_id, **kwargs))


def resolve_command(record: dict, cmd, **kwargs) -> tuple[str | None, str | None]:
    """The one verb a command takes now by its guards, or the reasons none
    does (``engine.row_admitted`` over ``engine.command_verbs``)."""
    from pipeline import engine

    verbs = engine.command_verbs(record, cmd)
    if not verbs:
        return None, engine.not_applicable(cmd.verb, engine.state_key(record))
    reasons, admitted = [], []
    for verb in verbs:
        why = engine.row_admitted(record, verb, command=cmd, **kwargs)
        (reasons if why else admitted).append(why.detail if why else verb)
    if len(admitted) > 1:
        raise AssertionError(f"{admitted} apply together")
    if admitted:
        return admitted[0], None
    return None, "; ".join(dict.fromkeys(reasons))


def apply_command(record, cmd, *, command_id="c", actor=OWNER, now=NOW, policy_=None,
                  operations=None, upstream_pr=None, branch_pulls=None, tracked_pull=None):
    """A command applied as the controller applies it: through the engine
    where the table defines it, through the compatibility layer otherwise."""
    from pipeline.steps import decide as controller

    receipt = {"command_id": command_id, "actor": dict(actor)}
    return taken(record, controller.apply_command(record, cmd, receipt,
                                                  policy=policy_ or policy(), now=now,
                                                  upstream_pr=upstream_pr,
                                                  branch_pulls=branch_pulls,
                                                  tracked_pull=tracked_pull))


def runner_loss(lost=(), cancels=None):
    """A stand-in for ``collect.classify_interruptions`` without annotation
    reads: the jobs whose ids are in ``lost`` lost their runner, and a
    cancelled job has the cause ``cancels`` names for its id (``unknown``
    when it names none)."""
    lost = frozenset(lost)
    cancels = dict(cancels or {})

    def classify(_api, _repository, snap):
        for jobs in snap.jobs_by_run.values():
            for job in jobs:
                job["runner_lost"] = job["id"] in lost
                if job.get("status") == "completed" and job.get("conclusion") == "cancelled":
                    job["cancel_cause"] = cancels.get(job["id"], "unknown")
    return classify


def ci_record(evidence_id: str, head: str, *, failing: str | None = None,
                contribution_id: str = "example--proj/12") -> dict:
    """CI evidence of ``head``: one job, failing when ``failing`` names it."""
    name = failing or "build riscv64"
    return {"schema_version": 1, "evidence_id": evidence_id, "contribution_id": contribution_id,
            "kind": "ci", "policy_version": "test", "collected_at": NOW,
            "summary": f".github/workflows/ci.yml run 7 attempt 1: {'failed' if failing else 'passed'}",
            "limitations": [], "debug_present": False,
            "ci": {"repository_id": 2, "repository": "riseproject-upstreaming/proj",
                   "head_sha": head, "base_sha": None, "test_merge_sha": None,
                   "workflow_id": 1, "workflow_path": ".github/workflows/ci.yml",
                   "workflow_sha": None, "event": "pull_request", "run_id": 7, "run_attempt": 1,
                   "jobs": [{"job_id": 1, "name": name, "status": "completed",
                             "conclusion": "failure" if failing else "success",
                             "executed": True, "runner_labels": ["ubuntu-24.04-riscv"]}],
                   "expected_wheels": [], "artifacts": []}}


COVERAGE_AREAS = ("build", "test", "release", "packaging", "documentation", "native_sources")


def plan(decision="develop", *, allowed_paths=None, admission_class="configuration_integration",
            covered=("a",), rationale="r"):
    """A verified plan as the planner delivers it: a decision, its
    admission class and allowed paths (for develop), and the path coverage
    of every required area (``covered`` paths in ``build``)."""
    if allowed_paths is None:
        allowed_paths = ["a"] if decision == "develop" else []
    coverage = [{"area": area, "paths": list(covered) if area == "build" else [],
                 "assessment": "assessed from the repository"} for area in COVERAGE_AREAS]
    return {"proposal": {"decision": decision, "rationale": rationale,
                         "admission_class": admission_class if decision == "develop" else None,
                         "allowed_paths": list(allowed_paths), "path_coverage": coverage}}


def accepted_loop(testcase) -> Path:
    """A report path whose review loop passes the trusted check, for tests of
    another step of the publication (``fork_push.preflight``)."""
    from unittest import mock

    testcase.enterContext(mock.patch("pipeline.worker_report.check_path", return_value={"review_loop": {}}))
    testcase.enterContext(mock.patch("scripts.review_loop.check"))
    return Path("report.json")


def without_review_loop(testcase):
    """Leave the review loop of the worker report unchecked for the rest of
    ``testcase``: these tests are about another check of the worker gate (the
    loop has its own, in ``tests/test_review_loop.py``)."""
    from unittest import mock

    testcase.enterContext(mock.patch("scripts.review_loop.check"))


def task_node(request: dict, record: dict, *, allowed_paths: list[str],
              context: dict | None = None) -> dict:
    """The task a run of ``request`` resolves (``tasks.task_data``, as the
    task file holds it) and the workflow that runs it."""
    from pipeline import tasks
    return {"payload": tasks.task_data(request, record, allowed_paths=allowed_paths,
                                       context=context),
            "workflow": tasks.workflow_for(request["task"])}


class FakeGitData:
    """The Git Data API of the forks under ``root`` (``<owner>/<name>.git``),
    as ``fork_push.API_REQUEST`` calls it: blobs, trees on a base tree, and
    commits that it signs with a fake ``gpgsig`` header the way GitHub signs
    them, returning the payload and the signature. ``calls`` lists every
    call; ``fail`` makes the call of that kind raise, ``tamper`` returns
    another SHA for it."""

    APP = ("riseproject-upstreaming[bot]",
           "359135081+riseproject-upstreaming[bot]@users.noreply.github.com")

    def __init__(self, root: Path):
        self.root = root
        self.calls: list[tuple[str, str]] = []
        self.commits: dict[str, dict] = {}
        self.fail: str | None = None
        self.tamper: str | None = None
        self.unsigned = False
        self.clock = 1_800_000_000

    def __call__(self, method: str, path: str, token, body):
        m = re.fullmatch(r"/repos/([^/]+/[^/]+)/git/(blobs|trees|commits)(?:/([0-9a-f]{40}))?",
                         path)
        assert m, path
        fork, kind, sha = m.groups()
        self.calls.append((method, kind))
        if self.fail == kind:
            from scripts import fork_push
            raise fork_push.SigningError(f"{method} {path}: HTTP 502")
        bare = self.root / f"{fork}.git"
        if method == "GET":
            return self.commits.get(sha, {"message": "Not Found"})
        out = {"blobs": self.blobs, "trees": self.trees, "commits": self.commits_}[kind](bare, body)
        if self.tamper == kind:
            out = dict(out, sha="f" * 40)
        return out

    def _run(self, bare: Path, *args: str, input: bytes | None = None, env=None) -> str:
        return subprocess.run(["git", "--git-dir", str(bare), *args], input=input, check=True,
                              capture_output=True, env=dict(os.environ, **(env or {}))
                              ).stdout.decode().strip()

    def blobs(self, bare: Path, body: dict) -> dict:
        import base64
        assert body["encoding"] == "base64"
        return {"sha": self._run(bare, "hash-object", "-w", "--stdin",
                                 input=base64.b64decode(body["content"]))}

    def trees(self, bare: Path, body: dict) -> dict:
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
            self._run(bare, "read-tree", body["base_tree"], env=env)
            lines = []
            for entry in body["tree"]:
                if entry["sha"] is None:
                    lines.append(f"0 {'0' * 40}\t{entry['path']}")
                else:
                    lines.append(f"{entry['mode']} {entry['sha']}\t{entry['path']}")
            self._run(bare, "update-index", "--index-info",
                      input=("\n".join(lines) + "\n").encode(), env=env)
            return {"sha": self._run(bare, "write-tree", env=env)}

    def commits_(self, bare: Path, body: dict) -> dict:
        self.clock += 1
        name, email = self.APP
        head = f"tree {body['tree']}\n" + "".join(f"parent {p}\n" for p in body["parents"]) \
            + f"author {name} <{email}> {self.clock} +0000\n" \
            + f"committer GitHub <noreply@github.com> {self.clock} +0000"
        payload = head + "\n\n" + body["message"]
        signature = "-----BEGIN PGP SIGNATURE-----\n\nfake\n-----END PGP SIGNATURE-----\n"
        raw = payload.encode() if self.unsigned else \
            (head + "\ngpgsig " + signature.replace("\n", "\n ") + "\n\n"
             + body["message"]).encode()
        sha = self._run(bare, "hash-object", "-t", "commit", "-w", "--stdin", input=raw)
        verification = ({"verified": False, "reason": "unsigned", "payload": None,
                         "signature": None} if self.unsigned else
                        {"verified": True, "reason": "valid", "payload": payload,
                         "signature": signature})
        self.commits[sha] = {"sha": sha, "tree": {"sha": body["tree"]},
                             "parents": [{"sha": p} for p in body["parents"]],
                             "message": body["message"], "verification": verification}
        return {"sha": sha}
