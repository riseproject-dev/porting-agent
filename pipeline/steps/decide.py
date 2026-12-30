# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""One controller tick (plan sections 5.3 and 9).

``tick`` is deterministic and side-effect free: it takes loaded state, the
policy and an ``Inputs`` snapshot collected read-only by ``collect.py``, and
returns staged state changes plus a list of *requested* effects (the tasks it
allocated, notifications). Nothing is executed here.

* In read-only mode (``policy.read_only``, the default) requested effects are
  reported only; trusted code, not a prompt, disables every publisher.
* No model call happens on an idle tick: work is selected only when there is
  an actionable planning, failure, or feedback item.
* A tick never waits for workers or builds.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from pipeline import (
    branches,
    collect,
    commands,
    effects,
    engine,
    handoff,
    intake,
    isolation,
    lifecycle,
    provisioning,
    schemas,
    task_build,
    tasks,
)
from pipeline.commands import URGENT, Command
from pipeline.common import (
    CONTROL_REPO,
    INTAKE_LABEL,
    contribution_file_id,
    validate_scope_paths,
)
from scripts import ci_rerun


@dataclass
class Inputs:
    now: datetime
    issues: list[dict] = field(default_factory=list)          # intake issues, freshly fetched
    tracking_issues: dict[int, dict] = field(default_factory=dict)  # every live issue's fresh description
    upstream_snapshots: dict[str, dict] = field(default_factory=dict)  # verified source ID / initial base
    comments: list[dict] = field(default_factory=list)        # {"issue_number", "comment", "event_body"}
    # The tracking issues that GitHub answers 404 or 410 on a direct read:
    # deleted by their owner.
    deleted_issues: frozenset[int] = frozenset()
    # What the observation of the locked upstream-PR wait found this tick, by
    # contribution: the reminder states a mismatch.
    handoff_observations: dict[str, dict] = field(default_factory=dict)
    # The upstream PR as the observation of this tick read it, by contribution
    # (``observe_ci.reads_upstream_pr_state``): whether it is open decides the
    # resume and the restart that depend on it.
    upstream_pr_observations: dict[str, dict] = field(default_factory=dict)
    # The open pull requests from `riscv64`, upstream and in the fork, as the
    # observation of this tick read them, by contribution
    # (``observe_ci.reads_upstream_branch_pulls``): none open admits the
    # refresh of `handoff.waiting_human`. A contribution whose read failed is
    # absent.
    upstream_branch_pulls: dict[str, list[str]] = field(default_factory=dict)
    # The pull request each posted `/upstreaming track` names, as the
    # collector read it (``collect.tracked_pulls``, by
    # ``collect.tracked_pull_key``): a command whose pull request was not
    # read, or cannot be tracked, is refused.
    tracked_pulls: dict[str, dict] = field(default_factory=dict)
    acceptances: dict[int, int] = field(default_factory=dict)     # issue id -> accepting actor id
    # The task ids (``active_task.dedupe_key``) of a task that returned a
    # Result in this tick or that has a run already. Such a task is never
    # launched again: a task allocated under one takes `allocate_task_retry`
    # or `exhaust_failed_tasks` in the same tick.
    spent_tasks: frozenset[str] = frozenset()
    # The outcome of the provisioning pass of this run, by contribution
    # (``provisioning.run``), with what the reconciler read back of the fork and
    # its development branch (``read``).
    provisions: dict[str, dict] = field(default_factory=dict)
    # The outcomes of the effects the controller made itself in the pass of
    # this run, by contribution (``effects.run``).
    effects: dict[str, dict] = field(default_factory=dict)
    # The head of the development branch the observation of this tick read,
    # by contribution, in every state it reads the branch (a human wait
    # too). A development task is not requested on a recorded head this read
    # contradicts (``_unrecorded_head``).
    observed_dev_heads: dict[str, str] = field(default_factory=dict)
    # The head each pushed Result names whose fold waits for its development
    # PR, read on the branch by this tick, by contribution.
    pushed_heads: dict[str, str] = field(default_factory=dict)
    # The recorded head of a development PR for which the observation of this


@dataclass
class TickResult:
    staged: list[tuple[str, dict]] = field(default_factory=list)   # (kind, record)
    requested_effects: list[dict] = field(default_factory=list)
    report: dict[str, Any] = field(default_factory=dict)

    def stage(self, kind: str, record: dict) -> None:
        self.staged.append((kind, record))


def _stage(res: TickResult, by_id: dict[str, dict], out: engine.Applied) -> dict:
    """Stage the record and the event of a row the tick took."""
    by_id[out.record["contribution_id"]] = out.record
    res.stage("contributions", out.record)
    res.stage("events", out.event)
    return out.record


def _iso(t: datetime) -> str:
    return t.isoformat()


def _actionable(c: dict) -> str | None:
    """What a coding agent could usefully do now, or None (no AI on idle)."""
    if c["paused"] or c["phase"] in lifecycle.TERMINAL | {"parked"}:
        return None
    if c.get("active_task"):
        return None   # a task was already requested for this contribution; wait for its outcome
    if c["activity"] in ("agent_running", "waiting_human", "waiting_ci", "waiting_ci_or_review"):
        return None
    if lifecycle.state_phase(engine.state_key(c)) == lifecycle.state_phase(lifecycle.TRACKING):
        return None   # a tracked PR is observed only; the pipeline never writes it
    if c["phase"] == "upstream_review" and c["activity"] == "fix_needed":
        return "upstream_revision"
    if engine.state_key(c) == lifecycle.SUBMISSION_PREPARING:
        # The rewrite is the one step of the preparation that requests a
        # task; the other steps are effects of the controller and CI.
        return tasks.SUBMISSION_REWRITE \
            if lifecycle.submission_step(c) == lifecycle.STEP_REWRITE else None
    if c["phase"] == "development" and c["activity"] == "fix_needed":
        return "development_repair"
    if engine.state_key(c) == "planning.idle":
        return "planning"
    return None


# The deadline recorded with a requested task (`active_task.deadline_at`): a
# worker run of up to 350 minutes (the agent job bound of `worker.md`), with
# time to spare for a run that waits for a runner. No row reads it: a task
# whose run ends without a usable Result is recovered by
# `allocate_task_retry` and `exhaust_failed_tasks`.
TASK_DEADLINE_HOURS = 18
PRIORITY = {"upstream_revision": 0, "submission_rewrite": 0,
            "development_repair": 1,
            "development_patch": 2, "planning": 3}

# The rows of the table that allocate a due task, by the state it is due in, in
# the order they are tried; their guards are exclusive. A request in
# `queued.idle` takes `begin_provisioning` and then gets its fork, each in a
# tick of its own, before any of these rows is taken from `planning.idle`.
ALLOCATIONS = {
    "planning.idle": ("dispatch_planning",),
    "development.fix_needed": ("request_repair", "request_patch"),
    lifecycle.SUBMISSION_PREPARING: ("request_submission_rewrite",),
    "upstream_review.fix_needed": ("request_upstream_revision", "request_review_revision"),
}
# The rows taken instead when a budget of that task is exhausted, as soon as
# their guard holds.
EXHAUSTIONS = {
    "planning.idle": ("exhaust_task_total", "exhaust_failed_tasks"),
    "development.fix_needed": ("exhaust_task_total", "exhaust_failed_tasks"),
    lifecycle.SUBMISSION_PREPARING: ("exhaust_task_total",),
    "upstream_review.fix_needed": ("exhaust_task_total", "exhaust_failed_tasks"),
}
# The facts the controller establishes for an allocation it is about to take:
# none, since no cap applies to the tasks in flight.
ALLOCATION_FACTS: frozenset[str] = frozenset()


def task_for(verb: str, record: dict) -> str:
    """The task an allocation row asks a worker for. ``request_patch`` asks
    for a repair when the record holds pending feedback for it to answer."""
    if verb == "dispatch_planning":
        return "planning"
    if verb == "request_submission_rewrite":
        return tasks.SUBMISSION_REWRITE
    if verb in ("request_upstream_revision", "request_review_revision"):
        return "upstream_revision"
    if verb == "request_repair" or record.get("pending_feedback_evidence_ids"):
        return "development_repair"
    return "development_patch"


SOURCE_UNVERIFIED = "source verification unavailable"


def _bind_source(c: dict, inputs: Inputs, by_id: dict[str, dict], res: TickResult,
                 source_blocked: dict[str, dict | None], policy: dict, now: str) -> None:
    """Bind the unbound upstream identity and base of ``c`` from this tick's
    verified snapshot of its upstream; a changed identity pauses it, and a
    source that cannot be verified blocks it for the tick. ``source_blocked``
    maps each blocked contribution to the snapshot that could not be read,
    or ``None``; a contribution is reported as deferred once, when it is
    blocked. A snapshot that was read starts ``github_failures`` again when
    it counts failed reads only."""
    cid = c["contribution_id"]
    rep = res.report
    snapshot = inputs.upstream_snapshots.get(c["upstream"]["full_name"])
    if snapshot is None:
        return
    if snapshot.get("error"):
        source_blocked[cid] = snapshot
        rep["deferred"].append({"contribution": cid, "why": SOURCE_UNVERIFIED})
        return
    if engine.only_reads_counted(c):
        c = engine.record_beside(
            c, "upstream_read", now=now,
            budget=dict(c["budget"], github_failures=lifecycle.fresh_github_failures()))
        by_id[cid] = c
        res.stage("contributions", c)
    current = c["upstream"].get("repository_id")
    if current is not None and current != snapshot["repository_id"]:
        source_blocked[cid] = None
        # The table verb for a changed identity sets the paused flag
        # with the controller's reason, clears the requested task, and keeps
        # the state (from an
        # `agent_running` state, the state in which the task is due).
        cause = f"upstream-identity-{snapshot['repository_id']}"
        match engine.dispatch(engine.try_apply_transition(
                c, "pause_on_identity_change", policy=policy, now=now, cause_id=cause,
                facts={"upstream_identity_changed"}), ("decide", "_bind_source")):
            case engine.Applied() as out:
                _stage(res, by_id, out)
            case engine.Skip():
                # Already paused or terminal: not paused again.
                pass
            case engine.Bug(refused):
                raise engine.TransitionRefused(refused, ("decide", "_bind_source"))
        return
    if c["upstream"].get("base_sha") is None \
            and c["upstream"].get("base_ref") not in (None, snapshot["base_ref"]):
        # The base is bound from a snapshot of the branch the record names
        # (the target branch the request asked for) only; a snapshot read
        # at another branch binds nothing, and a later tick reads it again.
        source_blocked[cid] = None
        rep["deferred"].append({"contribution": cid,
                                "why": "upstream snapshot is not of the requested base branch"})
        return
    if snapshot.get("full_name") and snapshot["full_name"] != c["upstream"]["full_name"]:
        # The same repository under the name GitHub gives it now: the record
        # follows it. The contribution id and the project keep the old name.
        c = engine.record_beside(c, "upstream_renamed", now=now,
                                 upstream=dict(c["upstream"], full_name=snapshot["full_name"]))
        by_id[cid] = c
        res.stage("contributions", c)
        rep.setdefault("upstream_renamed", []).append(
            {"contribution": cid, "full_name": c["upstream"]["full_name"]})
    updated = dict(c["upstream"])
    for key in ("repository_id", "base_ref", "base_sha"):
        if updated.get(key) is None:
            updated[key] = snapshot[key]
    if updated != c["upstream"]:
        changed = engine.record_beside(c, "upstream_identity_bound", now=now,
                                       upstream=updated)
        by_id[cid] = changed
        res.stage("contributions", changed)


# The states in which the record follows a base branch the upstream renamed
# while the upstream PR is open, each with the row it takes.
RENAMED_BASE_ROWS = {"upstream_review.waiting_ci_or_review": "follow_renamed_base",
                     "upstream_review.fix_needed": "follow_renamed_base",
                     "upstream_review.waiting_human": "resume_renamed_base"}


def _follow_renamed_base(c: dict, snapshot: dict, by_id: dict[str, dict],
                         res: TickResult, policy: dict, now: str) -> bool:
    """Follow a base branch the upstream renamed while the upstream PR is
    open: the collector verified that the PR the record names is open, that
    it targets the new name, and that the new name contains the recorded base
    commit (``snapshot["pr_base"]``). ``True`` once a row was taken."""
    verb = RENAMED_BASE_ROWS.get(engine.state_key(c))
    pr_base = snapshot.get("pr_base") or {}
    upstream, pr = c["upstream"], c.get("upstream_pr") or {}
    if verb is None or not pr_base or snapshot.get("base_ref") != upstream.get("base_ref") \
            or pr_base.get("pr_id") != pr.get("id") \
            or pr_base.get("base_sha") != upstream.get("base_sha") \
            or pr_base.get("base_ref") != snapshot.get("renamed_to"):
        return False
    details = {"base_ref": upstream["base_ref"], "renamed_to": pr_base["base_ref"],
               "pr_number": pr.get("number"), "base_sha": upstream["base_sha"]}
    match engine.dispatch(engine.try_apply_transition(
            c, verb, policy=policy, now=now, facts={"base_renamed_in_pr"},
            values={"upstream.base_ref": pr_base["base_ref"],
                    "upstream_pr.base_ref": pr_base["base_ref"]},
            cause_id=f"base-renamed-{pr_base['base_ref'][:100]}", details=details),
            ("decide", "_follow_renamed_base")):
        case engine.Applied() as out:
            _stage(res, by_id, out)
        case engine.Skip():
            return False
        case engine.Bug(refused):
            raise engine.TransitionRefused(refused, ("decide", "_follow_renamed_base"))
    res.report.setdefault("base_branch_renamed", []).append(
        {"contribution": c["contribution_id"], **details})
    return True


def _upstream_read_wait(c: dict) -> bool:
    """Whether ``c`` is in a wait that failed reads caused, which
    ``resume_upstream_read`` ends once the upstream is read again: a pending
    action of ``lifecycle.UPSTREAM_READ_KINDS`` that names the counter
    ``github_failures``."""
    pending = c.get("pending_human_action") or {}
    return engine.state_key(c) in lifecycle.UPSTREAM_READ_RESUMES \
        and pending.get("counter") == "github_failures" \
        and pending.get("kind") in lifecycle.UPSTREAM_READ_KINDS


def _snapshot_of_recorded_branch(c: dict, snapshot: dict) -> bool:
    """Whether ``snapshot`` read the branch the record names: a record that
    names none (a request that asked for the default branch, not bound yet)
    is read at the default branch, whatever its name."""
    recorded = c["upstream"].get("base_ref")
    return recorded is None or snapshot.get("base_ref") == recorded


def _resume_upstream_read(c: dict, snapshot: dict, by_id: dict[str, dict],
                          res: TickResult, policy: dict, now: str) -> None:
    """End a wait that failed reads caused once this tick read the upstream
    again (``_upstream_read_wait``). A snapshot of another branch than the
    record names, or of another repository id, says nothing about it, and a
    paused or non-quiescent record keeps the wait."""
    verb = "resume_upstream_read"
    if not _upstream_read_wait(c) or snapshot.get("error") or snapshot.get("repository_id") is None \
            or not _snapshot_of_recorded_branch(c, snapshot) \
            or snapshot.get("repository_id") != c["upstream"].get("repository_id"):
        return
    pending = c["pending_human_action"]
    details = {"base_ref": c["upstream"].get("base_ref"), "pending_human_action": pending["kind"],
               "repository": c["upstream"]["full_name"], "cause": "reads"}
    match engine.dispatch(engine.try_apply_transition(
            c, verb, policy=policy, now=now, facts={"upstream_read_again"},
            cause_id=f"upstream-read-r{c['revision']}", details=details),
            ("decide", "_resume_upstream_read")):
        case engine.Applied() as out:
            _stage(res, by_id, out)
        case engine.Skip():
            # Paused: the wait is kept.
            return
        case engine.Bug(refused):
            raise engine.TransitionRefused(refused, ("decide", "_resume_upstream_read"))
    res.report.setdefault("upstream_read_again", []).append(
        {"contribution": c["contribution_id"], **details})


def _defer(res: TickResult, cid: str, why: str) -> None:
    """Report ``cid`` as deferred for ``why``: the entry `_bind_source`
    already made for it in this tick is made more precise, so that a
    contribution is reported as deferred once."""
    for entry in res.report["deferred"]:
        if entry["contribution"] == cid and entry["why"] == SOURCE_UNVERIFIED:
            entry["why"] = why
            return
    res.report["deferred"].append({"contribution": cid, "why": why})


def _source_unavailable(c: dict, snapshot: dict, by_id: dict[str, dict],
                        res: TickResult, policy: dict, now: str) -> None:
    """Take the row for an upstream repository or base branch that could not
    be read in this tick, where the record needs it
    (``lifecycle.needs_base_branch``: a state of ``BASE_BRANCH_WAITS``, and
    in `handoff.preparing` only while the rewrite task is due). A
    request in `queued.idle` takes it from there; only a paused or
    non-quiescent contribution, or one in another state, stays deferred.

    A snapshot read at another branch than the record names says nothing
    about the record's branch: the collector reads one branch per upstream,
    and that snapshot never leads this record to a wait or a charge."""
    cid = c["contribution_id"]
    if not lifecycle.needs_base_branch(c):
        return
    if "ref" in snapshot and snapshot["ref"] != c["upstream"].get("base_ref"):
        _defer(res, cid, "upstream snapshot is not of the recorded base branch")
        return
    base_ref = snapshot.get("base_ref") or c["upstream"].get("base_ref")
    details: dict[str, Any] = {"base_ref": base_ref, "why": snapshot["error"]}
    if snapshot.get("missing"):
        verb, facts = "require_base_branch", {"base_branch_missing"}
        if snapshot.get("renamed_to"):
            details["renamed_to"] = snapshot["renamed_to"]
    else:
        current_repository = snapshot.get("scope") == "repository"
        budget = engine.github_failures(c)
        count = int(budget["count"])
        limit = lifecycle.budget_limit("github_failures", policy)
        spent = engine.source_reads_spent(c, policy, now)
        counted = engine.source_read_counted(c, policy, now)
        if not counted and not spent:
            # Counted at most once per spacing slot: a read in the same slot
            # writes nothing, so a burst of ticks adds no events and no
            # commits. A read that exhausts the budget is never held back.
            _defer(res, cid, "upstream read failed; counted at most once per spacing")
            return
        # The counted failed reads of the run, this one included when it is
        # counted, and how many of them could not read the repository
        # itself: the exhaustion names the cause of most of the run, not of
        # the last read only.
        failures = count + (1 if counted else 0)
        repository_failures = int(budget["repository"]) \
            + (1 if current_repository and counted else 0)
        if spent:
            repository = 2 * repository_failures > failures
            verb = "exhaust_github_failures"
        else:
            repository = current_repository
            verb = "record_source_unavailable"
        facts = {"base_branch_unread"} | ({"upstream_repository_unread"} if repository else set())
        details.update({"count": failures, "repository_failures": repository_failures,
                        "limit": limit,
                        "since": budget["since"] or now,
                        "minutes": int(lifecycle.policy_value(
                            policy, lifecycle.SOURCE_READS_MINUTES_KEY))})
        if repository or current_repository:
            details["repository"] = c["upstream"]["full_name"]
    match engine.dispatch(engine.try_apply_transition(
            c, verb, policy=policy, now=now, facts=facts,
            cause_id=f"source-r{c['revision']}", details=details),
            ("decide", "_source_unavailable")):
        case engine.Applied() as out:
            _stage(res, by_id, out)
        case engine.Skip(refused):
            _defer(res, cid, f"upstream read failed; {verb} is not taken: {refused.detail}")
            return
        case engine.Bug(refused):
            raise engine.TransitionRefused(refused, ("decide", "_source_unavailable"))
    if verb != "record_source_unavailable":
        res.report.setdefault("base_branch_unavailable", []).append(
            {"contribution": cid, "verb": verb,
             **{k: v for k, v in details.items() if k != "why"}})


def new_report(policy: dict, now: str) -> dict[str, Any]:
    """The report of the controller before anything is decided."""
    return {"at": now, "policy_version": policy["policy_version"],
            "read_only": policy["read_only"], "commands": [], "intake": [],
            "selected": [], "deferred": [], "alerts": [], "provisioning": [], "effects": []}


def tick(*, contributions: dict[str, dict], consumed: dict[int, dict],
         policy: dict, inputs: Inputs,
         skip: frozenset[str] = frozenset(), evidence: dict[str, dict] | None = None,
         others: Iterable[dict] = ()) -> TickResult:
    """``evidence`` is the store's evidence by id, from which the failing CI
    job of a head is decided when a task is due. ``skip`` names the
    contributions this tick does not process: nothing
    is staged or requested for them, and a command on their tracking issue
    is left unconsumed for the next tick. They still count as existing
    contributions.
    ``others`` are the records of the contributions of the other tracking
    issues, as the tick has left them so far (``tick._tick`` decides one
    tracking issue at a time). Nothing is decided for them: only intake (a
    parked upstream, an issue that is already a contribution) and the fork
    clash of a provisioning outcome read them.
    Every step that works on one contribution runs in an
    ``isolation.contribution`` block."""
    res = TickResult()
    now = _iso(inputs.now)
    by_id = {c["contribution_id"]: c for c in contributions.values()}
    others = list(others)
    rep = res.report
    rep.update(new_report(policy, now))

    # 1. Intake first, so a command posted on a brand-new request applies to it.
    # A project is parked while a contribution for its upstream is parked: a
    # new request cannot restart it, a refresh on that tracking issue does.
    parked = [c["upstream"]["full_name"] for c in [*by_id.values(), *others]
              if c["phase"] == "parked"]
    known = [c["tracking_issue"]["id"] for c in [*by_id.values(), *others]]
    for issue in inputs.issues:
        if issue.get("id") in known:
            continue      # already a contribution; the form is not re-read
        if issue.get("state") == "closed":
            # The collector lists open issues only. A closed issue of no
            # contribution was closed by a human before intake; one that a
            # status write closed belongs to a contribution and is known.
            rep["intake"].append({"issue": issue["number"], "decision": "closed",
                                  "detail": "the issue is closed and tracks no contribution"})
            continue
        try:
            req = intake.parse_request(issue, policy)
        except intake.IntakeError as e:
            rep["intake"].append({"issue": issue["number"], "decision": "invalid", "detail": str(e)})
            continue
        decision, detail = intake.admission_decision(
            req, accepted_by=inputs.acceptances.get(req.issue_id), policy=policy,
            parked_upstreams=parked, known_issue_ids=known)
        rep["intake"].append({"issue": req.issue_number, "decision": decision, "detail": detail})
        if decision != "accept":
            continue
        project_id = contribution_file_id(req.upstream.replace("/", "--").lower())
        cid = f"{project_id}/{req.issue_number}"
        if cid in skip:
            rep["intake"][-1] = {"issue": req.issue_number, "decision": "deferred",
                                 "detail": "the contribution is not processed in this tick"}
            continue
        rec = lifecycle.new_contribution(
            contribution_id=cid, project_id=project_id,
            issue={
                "id": req.issue_id,
                "number": req.issue_number,
                "url": f"https://github.com/{CONTROL_REPO}/issues/{req.issue_number}",
                "description": req.body,
                "description_digest": req.digest,
                "notes": req.notes,
            },
            upstream=req.upstream,
            distributions=list(req.distributions), base_ref=req.target_branch,
            policy_id=policy["policy_version"], now=now)
        by_id[cid] = rec
        known.append(req.issue_id)
        res.stage("contributions", rec)
        res.stage("events", {"schema_version": 1, "contribution_id": cid, "sequence": 0, "at": now,
                             "kind": "intake:accepted", "from": {}, "to": {"phase": "queued"},
                             "cause": {"type": "observation", "id": f"issue-{req.issue_id}"},
                             "revision_bumped": False})

    # Removing the intake label withdraws only an accepted request that has
    # not requested any task yet: in `queued.idle`, while its fork is
    # provisioned in `queued.provisioning`, or before its planning task is
    # allocated in `planning.idle` (`withdraw_request`, guarded by no task, no
    # plan, and no refresh). The fork of a withdrawn request stays. Once a
    # task exists, explicit lifecycle commands are required so an unlabeled
    # event cannot silently stop work.
    for cid, c in list(by_id.items()):
        if cid in skip:
            continue
        with isolation.contribution(cid, "intake_label"):
            issue = inputs.tracking_issues.get(c["tracking_issue"]["number"])
            labels = {label.get("name") if isinstance(label, dict) else label
                      for label in (issue or {}).get("labels", [])}
            if issue is None or INTAKE_LABEL in labels \
                    or engine.state_key(c) not in ("queued.idle", "queued.provisioning",
                                                   "planning.idle"):
                continue
            match engine.dispatch(engine.try_apply_transition(
                    c, "withdraw_request", policy=policy, now=now,
                    cause_id=f"issue-{c['tracking_issue']['id']}",
                    facts={"intake_label_removed"}), ("decide", "tick")):
                case engine.Applied() as out:
                    changed = out.record
                case engine.Skip():
                    # A task, a plan or a fork exists: only commands stop it.
                    continue
                case engine.Bug(refused):
                    raise engine.TransitionRefused(refused, ("decide", "tick"))
            by_id[cid] = changed
            res.stage("contributions", changed)
            res.stage("events", out.event)
            rep["intake"].append({"issue": c["tracking_issue"]["number"], "decision": "cancelled",
                                  "detail": f"{INTAKE_LABEL} label removed before task admission"})

    # A contribution whose tracking issue was deleted is withdrawn from any
    # state (`withdraw_deleted_issue`). The issue is not written to.
    for cid, c in list(by_id.items()):
        if cid in skip or c["phase"] in lifecycle.TERMINAL \
                or c["tracking_issue"]["number"] not in inputs.deleted_issues:
            continue
        with isolation.contribution(cid, "issue_deleted"):
            match engine.dispatch(engine.try_apply_transition(
                    c, "withdraw_deleted_issue", policy=policy, now=now,
                    cause_id=f"issue-{c['tracking_issue']['id']}",
                    facts={"tracking_issue_deleted"}), ("decide", "tick")):
                case engine.Applied() as out:
                    changed = out.record
                case engine.Skip():
                    continue
                case engine.Bug(refused):
                    raise engine.TransitionRefused(refused, ("decide", "tick"))
            by_id[cid] = changed
            res.stage("contributions", changed)
            res.stage("events", out.event)
            rep["intake"].append({"issue": c["tracking_issue"]["number"], "decision": "withdrawn",
                                  "detail": "the tracking issue was deleted"})

    # Bind initially unspecified source identities/bases from trusted API data,
    # never from the model's plan. Already-bound bases remain immutable. A
    # parked upstream is not read here: it is bound again below, in the same
    # tick, once a restart left `parked` and cleared it.
    source_blocked: dict[str, dict | None] = {}
    for cid, c in list(by_id.items()):
        if cid in skip or c["phase"] == "parked":
            continue
        with isolation.contribution(cid, "source_identity"):
            _bind_source(c, inputs, by_id, res, source_blocked, policy, now)

    # 2. Authorized commands, urgent stops first, all before any work is selected.
    decisions = []
    for item in inputs.comments:
        d = intake.accept_command(comment=item["comment"], issue_number=item["issue_number"],
                                  event_body=item.get("event_body"), policy=policy,
                                  consumed=consumed, now=now)
        decisions.append(d)
    decisions.sort(key=lambda d: 0 if d.command and d.command.verb in URGENT else 1)
    for d in decisions:
        if d.receipt["comment_id"] in consumed and not d.accepted:
            rep["commands"].append({"comment": d.receipt["comment_id"], "result": d.reason})
            continue
        target = _command_target(d, by_id)
        if target in skip:
            # Left unconsumed: the next tick reads the comment again.
            rep["commands"].append({"comment": d.receipt["comment_id"], "result": "deferred",
                                    "reason": "the contribution is not processed in this tick"})
            continue
        receipt = dict(d.receipt)
        if d.accepted and target is not None:
            # A stop command that cannot be applied makes its contribution
            # errored: the tick is computed again without it, so nothing is
            # launched for it.
            with isolation.contribution(target, "command"):
                receipt = _apply(d.command, receipt, by_id, inputs, res, now, policy,
                                 evidence or {})
        elif d.accepted:
            receipt = _apply(d.command, receipt, by_id, inputs, res, now, policy,
                             evidence or {})
        consumed[receipt["comment_id"]] = receipt
        res.stage("commands", receipt)
        rep["commands"].append({"comment": receipt["comment_id"], "result": receipt["result"],
                                "reason": receipt.get("reason")})

    # A restart from `parked` (`restart_generation`) cleared the upstream
    # identity and base: they are bound in this tick, before any task is
    # selected, from the snapshot read for the refresh. Every row that
    # allocates a task requires them; without a snapshot the record waits and
    # a later tick binds them.
    for cid, c in list(by_id.items()):
        if cid in skip or cid in source_blocked or c["phase"] in lifecycle.TERMINAL | {"parked"} \
                or all(c["upstream"].get(k) is not None
                       for k in ("repository_id", "base_ref", "base_sha")):
            continue
        with isolation.contribution(cid, "source_identity"):
            _bind_source(c, inputs, by_id, res, source_blocked, policy, now)

    # An upstream base branch that could not be read. In upstream review, a
    # branch renamed while the upstream PR is open is followed
    # (`follow_renamed_base`, `resume_renamed_base`). Where a task or the fork
    # provisioning is due otherwise: `require_base_branch` once the upstream
    # answered that it is missing, `exhaust_github_failures`
    # (naming the repository when most counted reads could not read the
    # repository itself) once `github_failures` is exhausted, the charge of
    # `record_source_unavailable` otherwise, at most once per spacing.
    for cid, snapshot in list(source_blocked.items()):
        if cid in skip or snapshot is None:
            continue
        with isolation.contribution(cid, "source_unavailable"):
            if not _follow_renamed_base(by_id[cid], snapshot, by_id, res, policy, now):
                _source_unavailable(by_id[cid], snapshot, by_id, res, policy, now)

    # A wait that failed reads caused ends once the upstream is read again
    # (`resume_upstream_read`), after the commands, so that a resume posted
    # in the same tick is taken as posted.
    for cid, c in list(by_id.items()):
        if cid in skip or cid in source_blocked:
            continue
        snapshot = inputs.upstream_snapshots.get(c["upstream"]["full_name"])
        if snapshot is None:
            continue
        with isolation.contribution(cid, "upstream_read_again"):
            _resume_upstream_read(c, snapshot, by_id, res, policy, now)

    # 2b. Reminders of a pending human step: the table's `record_reminder`, in
    # every state of kind gate, human_wait, or locked, once
    # `human_sla_business_days.reminder` business days have passed since the
    # request or the last reminder. Suppressed while paused.
    reminders = []
    reminder_states = set(lifecycle.rule_states("record_reminder"))
    for cid, c in list(by_id.items()):
        if cid in skip or engine.state_key(c) not in reminder_states:
            continue
        with isolation.contribution(cid, "reminder"):
            # The details are read only once the reminder is due.
            match engine.dispatch(engine.try_apply_one_of(
                    c, ("record_reminder",), policy=policy, now=now,
                    cause_id=f"reminder-{c['revision']}",
                    prepare=lambda _verb, c=c, cid=cid: {"details": reminder_details(
                        c, inputs.handoff_observations.get(cid), policy)}),
                    ("decide", "tick"), "record_reminder"):
                case engine.Applied() as out:
                    _stage(res, by_id, out)
                case engine.Skip():
                    # Not due yet, or suppressed while paused.
                    continue
                case engine.Bug(refused):
                    raise engine.TransitionRefused(refused, ("decide", "tick"))
            reminders.append({"contribution": cid, "state": engine.state_key(c),
                              "pending_human_action": c["pending_human_action"]["kind"]})
    if reminders:
        rep["reminders"] = reminders

    # The fork and the development branch, which the controller creates
    # itself before planning: the outcome of the pass of this run is folded
    # for the request in `queued.provisioning` it names.
    for cid, outcome in inputs.provisions.items():
        if cid in skip or cid not in by_id:
            continue
        with isolation.contribution(cid, "provisioning"):
            _fold_provisioning(by_id[cid], outcome, by_id, res, now, policy,
                               blocked=cid in source_blocked, others=others)

    # The remote effects the controller made itself in the pass of this run
    # (``effects.run``): the development PR of a published head, CI started
    # or rerun on a head, the upstream branch, and the submission package.
    # Each outcome is folded for the contribution it names: the row of a
    # read-back, a write beside the table, or, for a failed call, no row and
    # one count of `github_failures`.
    for cid, outcome in inputs.effects.items():
        if cid in skip or cid not in by_id:
            continue
        with isolation.contribution(cid, "effect"):
            _fold_effect(by_id[cid], outcome, by_id, res, now, policy)
    # The waits of those effects: a rewrite whose artifact expired, and
    # `github_failures` spent without a read-back.
    for cid in list(by_id):
        if cid in skip:
            continue
        with isolation.contribution(cid, "effect"):
            _effect_waits(by_id[cid], inputs, by_id, res, now, policy, evidence or {})

    # 8-10. Select the work that is due. In a
    # state of the table, a task is allocated by the row the table names for
    # it, and an exhausted budget takes its exhaustion row instead.
    evidence = evidence or {}
    # Provisioning begins: a bound request in `queued.idle` that is not
    # paused takes `begin_provisioning` in a commit of its own. The pass of a
    # later run creates its fork from the committed `queued.provisioning`,
    # and its planning task is allocated from `planning.idle` after that.
    begun: set[str] = set()
    for cid, c in list(by_id.items()):
        if cid in skip or cid in source_blocked or engine.state_key(c) != "queued.idle":
            continue
        with isolation.contribution(cid, "begin_provisioning"):
            match engine.dispatch(engine.try_apply_transition(
                    c, "begin_provisioning", policy=policy, now=now,
                    cause_id=f"tick-r{c['revision']}",), ("decide", "tick")):
                case engine.Applied() as out:
                    _stage(res, by_id, out)
                    begun.add(cid)
                case engine.Skip(refused):
                    # The request waits in `queued.idle`: the report says on what.
                    res.report.setdefault("deferred", []).append(
                        {"contribution": cid, "why": refused.detail})
                case engine.Bug(refused):
                    raise engine.TransitionRefused(refused, ("decide", "tick"))
    candidates = []
    for c in by_id.values():
        if c["contribution_id"] in skip:
            continue
        with isolation.contribution(c["contribution_id"], "task_selection"):
            if c["contribution_id"] in source_blocked:
                continue
            kind = _actionable(c)
            if kind is None:
                continue
            if c["contribution_id"] in begun:
                rep["deferred"].append({"contribution": c["contribution_id"],
                                        "why": "planning began in this tick; its task is "
                                               "allocated in a later tick"})
                continue
            if engine.state_key(c) not in lifecycle.LIFECYCLE:
                continue  # a state the table does not have requests no task
            due = c
            moved = _unrecorded_head(due, inputs)
            if moved:
                rep["deferred"].append({"contribution": c["contribution_id"], "why": moved})
                continue
            ci = _recorded_ci_evidence(due, evidence)
            facts = ALLOCATION_FACTS
            state = engine.state_key(due)
            pr_due = pushed_head_without_pr(
                due, inputs.pushed_heads.get(c["contribution_id"]),
                inputs.observed_dev_heads.get(c["contribution_id"]))
            if pr_due and not engine.task_total_spent(due, policy):
                # The task builds on the development branch its PR shows; the
                # controller opens the PR of the head first, so a task never
                # runs on a branch no PR shows. A spent `task_total` takes
                # its exhaustion row below instead.
                rep["deferred"].append({"contribution": c["contribution_id"],
                                        "why": f"the development PR of {pr_due} is opened first"})
                continue
            exhaustions = EXHAUSTIONS.get(state, ())
            if exhaustions:
                # The exhaustion row of a spent budget is taken instead of
                # the allocation.
                match engine.dispatch(engine.try_apply_one_of(
                        due, exhaustions, policy=policy, now=now, ci_evidence=ci, cause_id=f"tick-r{due['revision']}",
                        prepare=lambda verb, due=due, ci=ci: _exhaustion_kwargs(
                            due, verb, ci, policy, now)),
                        ("decide", "tick"), "|".join(exhaustions)):
                    case engine.Applied() as out:
                        _exhaust(due, out, ci, by_id, res, policy, now)
                        continue
                    case engine.Skip():
                        # Every budget remains: the task is allocated below.
                        pass
                    case engine.Bug(refused):
                        raise engine.TransitionRefused(refused, ("decide", "tick"))
            allocations = ALLOCATIONS.get(state, ())
            if not allocations:
                rep["deferred"].append({"contribution": c["contribution_id"],
                                        "why": f"no task is allocated in {state}"})
                continue
            verb, why, allocated = _due_allocation(due, allocations, facts, ci, inputs,
                                                   policy, now)
            if verb is None:
                rep["deferred"].append({"contribution": c["contribution_id"], "why": why})
                continue
            # The task is allocated only when its task file can be
            # committed: the dry run builds the task file of the task the row
            # would request. When it cannot, nothing is
            # allocated or charged: it is a failure of the pipeline, not of
            # the contribution, and the check is made again in the next tick
            # (after a change of the code, or of what the task is built from).
            unbuildable = task_build.dry_run(allocated, evidence or {})
            if unbuildable:
                cause = (f"the task file could not be built: {unbuildable}; a failure of the "
                         "pipeline, not of the contribution")
                rep["deferred"].append({"contribution": c["contribution_id"],
                                        "why": f"held: {cause}"})
                rep["alerts"].append({"contribution": c["contribution_id"],
                                      "alert": f"{verb} is held until the pipeline code "
                                               f"changes: {cause}"})
                continue
            kind = task_for(verb, due)
            candidates.append((PRIORITY[kind], c["updated_at"], kind, c, verb))
    candidates.sort(key=lambda x: (x[0], x[1]))
    allocate(candidates, skip=skip, evidence=evidence, inputs=inputs, now=now, policy=policy,
             res=res, by_id=by_id)

    if policy["read_only"]:
        rep["note"] = "read-only: requested effects are reported, not executed"
    return res


def allocate(candidates: list, *, skip: frozenset[str], evidence: dict, inputs: Inputs,
             now: str, policy: dict, res: TickResult, by_id: dict) -> None:
    """Allocate the task of every candidate (``(priority, updated_at, kind,
    record, verb)``, in that order) by the row the table names for it. No cap
    applies: every due task is allocated in the tick it is due."""
    rep = res.report
    for _p, _t, kind, c, verb in candidates:
        if c["contribution_id"] in skip:
            continue
        with isolation.contribution(c["contribution_id"], "task_selection"):
            claimed = c
            ci = evidence.get(claimed.get("last_ci_evidence_id") or "")
            cluster = engine.recorded_failing_job(claimed, ci)[1]
            request = _task_request(claimed, kind, inputs, now)
            source = engine.state_key(claimed)
            claimed = _stage(res, by_id, engine.applied(engine.try_apply_transition(
                claimed, verb, policy=policy, now=now, cause_id=request["dedupe_key"],
                facts=ALLOCATION_FACTS,
                values={"active_task": request}, ci_evidence=ci,
                details={"task": kind, "work": request["dedupe_key"],
                         **({"cluster": cluster} if cluster else {})}), ("decide", "allocate")))
            # Only the rows that request patch or revision task carry the
            # pending feedback (`active_task.feedback_evidence_ids`); a
            # planning task carries none and keeps it pending. The submission
            # rewrite task names what it answers in its context.
            carried = claimed["active_task"].get("feedback_evidence_ids") or []
            expected = (list(c.get("pending_feedback_evidence_ids") or [])
                        if _carries_feedback(source, verb)
                        else [])
            if kind not in tasks.SUBMISSION_TASKS and carried != expected:
                raise lifecycle.TransitionError(
                    f"{verb}: the task carries {carried}, not {expected}")
            # A row that keeps the revision can name a task that already
            # returned a Result or has a run. That task has no usable Result
            # left: it is never launched again, and a fresh task is allocated
            # within `failed_tasks` (`allocate_task_retry`), or the
            # contribution waits for a human (`exhaust_failed_tasks`).
            claimed = _retry_spent_task(claimed, inputs, res, policy)
            by_id[c["contribution_id"]] = claimed
            if not claimed.get("active_task"):
                continue
            aw = claimed["active_task"]
            work = {
                "type": "submit_task",
                "dedupe_key": aw["dedupe_key"],
                "contribution_id": c["contribution_id"],
                "generation": aw["generation"],
                "revision": aw["revision"],
                "expected_head": lifecycle.recorded_head(claimed),
                "task": kind,
                "reason_ids": aw["reason_ids"],
                "feedback_evidence_ids": list(aw.get("feedback_evidence_ids") or []),
            }
            res.requested_effects.append(work)
            rep["selected"].append({"contribution": c["contribution_id"], "task": kind})


def terminal_task(c: dict, aw: dict, run_state: str, *, now: datetime,
                  policy: dict, details: dict | None = None
                  ) -> tuple[dict | None, dict | None, str]:
    """The table's row for a requested task whose run ended, or never
    started, without a usable Result: the record, its event, and the decision
    for the report. ``run_state`` says how the run ended (``completed``,
    ``unstarted``, or ``spent`` for a task that already returned a Result).
    ``details`` (why the run has no usable Result: ``worker_run``,
    ``run_conclusion``, ``result``) are added to the event details. A state
    outside the table has no row: nothing is decided."""
    iso = now.isoformat()
    if engine.state_key(c) not in lifecycle.LIFECYCLE:
        return None, None, f"A terminal task in {engine.state_key(c)}, a state the table does not have"
    facts = {"task_terminal_without_result"}
    details = {"run_state": run_state, "work": aw["dedupe_key"]} | (details or {})
    fresh = _fresh_task(c, aw, now)
    if details.get("pipeline_failure"):
        # The run of the task failed before its agent for a failure of the
        # pipeline, which has since been corrected, or a human launched the
        # controller, or the backoff of a free relaunch passed: a fresh task,
        # with nothing charged. A free relaunch at the same version is
        # counted on the task, so the free relaunches of one version are
        # bounded across tasks.
        failure = details["pipeline_failure"]
        if failure.get("review_free"):
            # A Result that no review covers: its free relaunches are counted
            # in their own field (`review_free`), and the count of the version
            # gate (`pipeline_free`) is carried on untouched, so the two kinds
            # of failure never reset each other.
            fresh["review_free"] = failure["review_free"]
            if aw.get("pipeline_free"):
                fresh["pipeline_free"] = aw["pipeline_free"]
        else:
            if failure.get("free_count"):
                fresh["pipeline_free"] = {"version": failure["version"],
                                          "count": failure["free_count"]}
            else:
                fresh.pop("pipeline_free", None)
            if aw.get("review_free"):
                fresh["review_free"] = aw["review_free"]
        match engine.dispatch(engine.try_apply_transition(
                c, "reallocate_after_pipeline_failure", policy=policy, now=iso,
                cause_id=f"run-{run_state}",
                facts=facts | {"pipeline_failure", "pipeline_failure_cleared"},
                values={"active_task": fresh}, details=details),
                ("decide", "terminal_task")):
            case engine.Applied() as out:
                return (out.record, out.event,
                        "new revision for a task whose run failed before its agent for a "
                        "failure of the pipeline; nothing is charged")
            case engine.Skip(refused):
                return None, None, f"A terminal task: {refused.detail}"
            case engine.Bug(refused):
                raise engine.TransitionRefused(refused, ("decide", "terminal_task"))
    # `allocate_task_retry` is guarded by the bound upstream identity. A
    # record without it never reaches this point: it holds a task only once a
    # row guarded by the same identity allocated it, the identity is cleared
    # only by `restart_generation`, which clears the task in the same row,
    # and binding fills unbound fields only. Were it unbound all the same,
    # nothing is decided for the record (``Skip``).
    match engine.dispatch(engine.try_apply_transition(
            c, "allocate_task_retry", policy=policy, now=iso, cause_id=f"run-{run_state}",
            facts=facts, values={"active_task": fresh}, details=details),
            ("decide", "terminal_task")):
        case engine.Applied() as out:
            failed = out.record["budget"]["failed_tasks"]
            limit = lifecycle.budget_limit("failed_tasks", policy)
            return (out.record, out.event,
                    f"new revision for a terminal task, failed task {failed} of {limit}")
        case engine.Take(verb="exhaust_failed_tasks"):
            spent = engine.exhausted(c, ("task_total",), policy=policy, now=iso) \
                or ["failed_tasks"]
            out = engine.applied(engine.try_apply_transition(
                c, "exhaust_failed_tasks", policy=policy, now=iso, cause_id=f"run-{run_state}",
                facts=facts, details=details | {"exhausted": spent}),
                ("decide", "terminal_task"))
            return out.record, out.event, "automatic task recovery exhausted; waiting for a human"
        case engine.Skip(refused):
            return None, None, f"A terminal task: {refused.detail}"
        case engine.Bug(refused):
            raise engine.TransitionRefused(refused, ("decide", "terminal_task"))


def _fresh_task(c: dict, aw: dict, now: datetime) -> dict:
    """The task request that replaces the terminal task ``aw`` of ``c``: a
    fresh task at the next revision, not launched yet."""
    generation, revision = int(c.get("generation", 0)), c["revision"] + 1
    # The free relaunches of a version belong to the task that failed: only
    # `reallocate_after_pipeline_failure` carries them on (`terminal_task`).
    aw = {k: v for k, v in aw.items() if k not in ("pipeline_free", "review_free")}
    return dict(aw, dedupe_key=tasks.task_key(c["contribution_id"], generation, revision,
                                                   aw["task"], engine.head_reruns(c)["count"]),
                generation=generation, revision=revision, requested_at=now.isoformat(),
                deadline_at=(now + timedelta(hours=TASK_DEADLINE_HOURS)).isoformat(),
                launched_at=None)


def _retry_spent_task(record: dict, inputs: Inputs, res: TickResult, policy: dict) -> dict:
    """``record`` once the task it was just allocated no longer names a task
    in ``inputs.spent_tasks``: each spent task takes ``allocate_task_retry``
    (a fresh task at a new revision) or ``exhaust_failed_tasks``, which
    clears the task."""
    while record.get("active_task") and \
            record["active_task"]["dedupe_key"] in inputs.spent_tasks:
        spent = record["active_task"]["dedupe_key"]
        new, event, decision = terminal_task(record, record["active_task"], "spent",
                                             now=inputs.now, policy=policy)
        if new is None:
            raise lifecycle.TransitionError(f"A task {spent} is spent: {decision}")
        res.stage("contributions", new)
        res.stage("events", event)
        res.report.setdefault("spent_task", []).append(
            {"contribution": record["contribution_id"], "work": spent, "decision": decision})
        record = new
    return record


def _carries_feedback(state: str, verb: str) -> bool:
    """Whether the allocation row ``verb`` of ``state`` sets the pending
    feedback its task carries (``active_task.feedback_evidence_ids``)."""
    return lifecycle.TASK_FEEDBACK in lifecycle.find_edge(state, verb).transition.effects.sets


class MissingEvidence(LookupError):
    """The evidence a record names is not in the state store."""


def _unrecorded_head(record: dict, inputs: Inputs) -> str | None:
    """Why a development task is not requested this tick: the observation of
    this tick read the development branch at a head other than the recorded
    one, which a row of this tick (a resume from a human wait, which is not
    observed) did not record. A task built on the recorded head would be
    stale; the next observation takes ``record_head_change`` in
    ``development.fix_needed``, and a task, when still due, is requested on the
    observed head."""
    if engine.state_key(record) != "development.fix_needed":
        return None
    observed = inputs.observed_dev_heads.get(record["contribution_id"])
    if observed and observed != (record.get("fork") or {}).get("head_sha"):
        return (f"the development branch is at {observed[:12]}, not at the recorded head; "
                "the head is recorded before a task is requested")
    return None


def _recorded_ci_evidence(record: dict, evidence: dict[str, dict]) -> dict | None:
    """The evidence at ``last_ci_evidence_id``, which the allocation and
    exhaustion rows read to decide the failing CI job of the head.

    Evidence is never removed from the store, so a record that names
    evidence the store does not hold cannot be decided: it is an unexpected
    error of that contribution (``isolation.ProcessingError``), which
    ``pause_on_processing_error`` records and posts on its tracking issue."""
    evidence_id = record.get("last_ci_evidence_id")
    if evidence_id and evidence_id not in evidence:
        raise MissingEvidence(f"last_ci_evidence_id {evidence_id} names evidence that is "
                              "not in the state store")
    return evidence.get(evidence_id or "")




def _exhaustion_values(record: dict, verb: str, ci: dict | None, policy: dict,
                       now: str) -> tuple[dict, dict]:
    """The values an exhaustion row sets that the engine cannot derive, and
    the event details that state the spent counters."""
    if verb == "exhaust_task_total":
        return {}, {"counter": "task_total",
                    "count": int(record["budget"].get("attempts_used", 0)),
                    "limit": lifecycle.budget_limit("task_total", policy)}
    cluster = engine.recorded_failing_job(record, ci)[1]
    return {}, {"counter": "failed_tasks",
                "count": int(record["budget"].get("failed_tasks", 0)),
                "limit": lifecycle.budget_limit("failed_tasks", policy),
                **({"cluster": cluster} if cluster else {})}


def _due_allocation(due: dict, allocations: tuple[str, ...], facts: frozenset, ci: dict | None,
                    inputs: Inputs, policy: dict,
                    now: str) -> tuple[str | None, str | None, dict | None]:
    """The row that allocates the task due in this state, or why none
    applies, and the record after it: evaluated here (nothing is staged),
    and taken by the allocation."""
    match engine.dispatch(engine.try_apply_one_of(
            due, allocations, policy=policy, now=now, facts=facts, ci_evidence=ci,
            prepare=lambda verb: {"values": {"active_task": _task_request(
                due, task_for(verb, due), inputs, now)}}),
            ("decide", "_due_allocation"), "|".join(allocations)):
        case engine.Applied() as allocation:
            return allocation.verb, None, allocation.record
        case engine.Skip(refused):
            return None, refused.detail, None
        case engine.Bug(refused):
            raise engine.TransitionRefused(refused, ("decide", "_due_allocation"))


def _exhaustion_kwargs(record: dict, verb: str, ci: dict | None, policy: dict,
                       now: str) -> dict:
    """The arguments of the exhaustion row ``verb`` that depend on it."""
    values, details = _exhaustion_values(record, verb, ci, policy, now)
    return {"values": values, "details": details}


def _exhaust(due: dict, out: engine.Applied, ci: dict | None, by_id: dict, res: TickResult,
             policy: dict, now: str) -> None:
    """Stage the exhaustion row ``out`` taken from ``due``."""
    _stage(res, by_id, out)
    _values, details = _exhaustion_values(due, out.verb, ci, policy, now)
    res.report.setdefault("exhausted", []).append(
        {"contribution": due["contribution_id"], "verb": out.verb, **details})


def _task_request(record: dict, kind: str, inputs: Inputs, now: str) -> dict:
    """The requested task (``active_task``) for ``kind`` at the record's
    generation and revision. Its reason ids are the pending feedback it
    carries, then the CI evidence and the plan."""
    from datetime import timedelta

    generation, revision = int(record.get("generation", 0)), record["revision"]
    reason_ids: list[str] = []
    if kind in tasks.SUBMISSION_TASKS:
        # The plan (with its contribution guidelines) and the CI evidence
        # of the candidate head the rewrite and the review describe.
        reason_ids = [i for i in (record.get("plan_evidence_id"),
                                  record.get("last_ci_evidence_id")) if i]
    if kind in ("development_repair", "upstream_revision"):
        reason_ids = list(dict.fromkeys(
            list(record.get("pending_feedback_evidence_ids") or [])
            + ([record["last_ci_evidence_id"]] if record.get("last_ci_evidence_id") else [])
            + ([record["plan_evidence_id"]] if record.get("plan_evidence_id") else [])))
    if not reason_ids and record.get("plan_evidence_id"):
        reason_ids = [record["plan_evidence_id"]]
    request = {
        "dedupe_key": tasks.task_key(record["contribution_id"], generation, revision, kind,
                                          engine.head_reruns(record)["count"]),
        "task": kind, "generation": generation, "revision": revision, "attempt": 1,
        "requested_at": now,
        "deadline_at": (inputs.now + timedelta(hours=TASK_DEADLINE_HOURS)).isoformat(),
        "launched_at": None, "reason_ids": reason_ids}
    frozen_issue = record["tracking_issue"]
    keys = ("id", "number", "url", "description", "description_digest")
    if all(key in frozen_issue for key in keys):
        request["tracking_issue"] = {key: frozen_issue[key] for key in keys}
    else:
        # Compatibility for records created before intake-level freezing.
        issue = inputs.tracking_issues.get(record["tracking_issue"]["number"]) or next(
            (i for i in inputs.issues if i["number"] == record["tracking_issue"]["number"]), None)
        if issue is not None:
            request["tracking_issue"] = collect.tracking_issue_context(issue, frozen_issue)
    return request


def reminder_details(record: dict, observation: dict | None = None,
                     policy: dict | None = None) -> dict:
    """What a reminder repeats: the pending human action, when it was
    requested, and, where the step binds to a head, the revision and head.
    In the locked upstream-PR wait it also carries the link to the posted
    package, the human who requested the submission, and what the
    observation of this tick found that does not match."""
    pending = record["pending_human_action"]
    heads = {"handoff.awaiting_submission": (record.get("handoff_request") or {}).get("head"),
             "handoff.waiting_upstream_pr": record.get("clean_head_sha")}
    state = engine.state_key(record)
    details = {"pending_human_action": pending["kind"], "requested_at": pending["requested_at"],
               "previous_reminder_at": pending.get("reminded_at"),
               **({"bound_to": {"revision": record["revision"], "head": heads[state]}}
                  if state in heads else {})}
    if state == "handoff.waiting_upstream_pr":
        details["package_url"] = (record.get("handoff_request") or {}).get("comment_url")
        details["submitter"] = ((record.get("handoff_approval") or {}).get("actor") or {}).get("login")
        details["mismatch"] = (observation or {}).get("mismatch")
    return details


def _waited(record: dict, now: str, minutes: int) -> bool:
    """Whether ``minutes`` have passed since the record last changed."""
    since = record.get("updated_at")
    if not isinstance(since, str):
        return False
    return datetime.fromisoformat(now) - datetime.fromisoformat(since) >= timedelta(minutes=minutes)


def pushed_head_without_pr(record: dict, pushed: str | None,
                           observed: str | None) -> str | None:
    """The pushed head whose development PR is opened before CI is
    awaited, or ``None``: in `development.agent_running`, the head the
    worker run pushed, which the tick read on the branch (``pushed``; its
    Result is folded once the PR is recorded); in
    `development.fix_needed`, the head on the branch (the observed one, else
    the recorded one) when it is not the base; in `development.waiting_ci`,
    which requires the PR, the recorded head of a record that waits for CI
    without one (a loaded record the invariant heals) when it is not the
    base. Only a record without a PR has one."""
    fork = record.get("fork") or {}
    if fork.get("pr_number") is not None or not fork.get("repository_id"):
        return None
    state = engine.state_key(record)
    base = record["upstream"].get("base_sha")
    if state == "development.agent_running":
        return pushed if pushed and pushed != fork.get("head_sha") and pushed != base else None
    if state == "development.fix_needed":
        head = observed or fork.get("head_sha")
        return head if head and head != base else None
    if state == "development.waiting_ci":
        head = fork.get("head_sha")
        return head if head and head != base else None
    return None


def _count_failed_call(c: dict, by_id: dict, res: TickResult, now: str) -> dict:
    """Count one pass in which a call of an effect failed in
    `github_failures`, beside the table: no row is taken for it."""
    budget = dict(c["budget"], github_failures=engine.count_github_failure(c, now))
    counted = engine.record_beside(c, "github_call_failed", now=now, budget=budget)
    by_id[c["contribution_id"]] = counted
    res.stage("contributions", counted)
    return counted


def _take_effect_row(c: dict, verbs: tuple[str, ...], by_id: dict, res: TickResult, now: str,
                     policy: dict, *, cause_id: str, facts: set[str],
                     values: dict | None = None, details: dict | None = None) -> str | None:
    """Take the one row of ``verbs`` the record's state has for an effect,
    and return its verb; ``None`` when the table does not take it now (the
    record changed in this tick, or is paused), which the next pass reads
    again."""
    state = lifecycle.LIFECYCLE[engine.state_key(c)]
    present = [verb for verb in verbs if any(key[0] == verb for key in state.transitions)]
    if not present:
        return None
    verb = present[0]
    match engine.dispatch(engine.try_apply_transition(
            c, verb, policy=policy, now=now, cause_id=cause_id, facts=facts, values=values,
            details=details), ("decide", "_take_effect_row")):
        case engine.Applied() as out:
            _stage(res, by_id, out)
            return out.verb
        case engine.Skip(refused):
            res.report.setdefault("deferred", []).append(
                {"contribution": c["contribution_id"], "why": refused.detail})
            return None
        case engine.Bug(refused):
            raise engine.TransitionRefused(refused, ("decide", "_take_effect_row"))


# The rows an outcome of an effect takes on its read-back, or for what it
# read instead.
EFFECT_ROWS = ("open_development_pr", "confirm_clean_head", "confirm_submission_package",
               "return_for_repair", "require_branch_intervention")
# The row taken once `github_failures` is spent without a read-back.
EFFECT_EXHAUSTIONS = ("exhaust_github_failures",)
# The effects whose failed call is counted in `github_failures`; a rerun that
# fails is asked for again by the observation, within `test_reruns`,
# and CI is started on a head once.
COUNTED_EFFECTS = frozenset({effects.DEVELOPMENT_PR, effects.UPSTREAM_BRANCH,
                             effects.SUBMISSION_PACKAGE})
# The effects that start CI on a development PR head, once per head.
CI_STARTS = frozenset({effects.CI_BOOTSTRAP, effects.CI_WORKFLOWS})


def _fold_effect(c: dict, outcome: dict, by_id: dict, res: TickResult, now: str,
                 policy: dict) -> None:
    """Fold the outcome of the effect the pass of this run made for the
    record (``effects.run``): the row of a matching read-back
    (`open_development_pr`, `confirm_clean_head`,
    `confirm_submission_package`), the row of what the effect read instead
    (`return_for_repair`, which keeps the recorded CI evidence, and
    `require_branch_intervention`), or the write
    beside the table of a rerun or a CI start. A failed or unclear call
    takes no row: it is counted in `github_failures`, and once the count is
    spent the row into the human wait is taken (``_effect_waits``). A CI
    start or a rerun that failed before its fork token is not folded. An
    outcome that does not name the record's state and revision (a command
    of this tick changed it), or that is of another step of
    `handoff.preparing` than the one that is due, is reported and not
    folded: the next pass reads again."""
    cid = c["contribution_id"]
    effect, status = outcome.get("effect"), outcome.get("status")
    report = {"contribution": cid, "effect": effect, "status": status,
              **({"reason": outcome["reason"]} if outcome.get("reason") else {})}
    res.report["effects"].append(report)
    if outcome.get("revision") != c["revision"] or outcome.get("state") != engine.state_key(c) \
            or c.get("paused"):
        report["folded"] = False
        return
    if effect in effects.HANDOFF_EFFECTS.values() and effect != effects.handoff_effect(c):
        # A row of this tick moved `handoff.preparing` to another step.
        report["folded"] = False
        return
    taken: str | None = None
    common = {"by_id": by_id, "res": res, "now": now, "policy": policy}
    if effect == effects.DISABLE_WORKFLOWS and status != effects.CONFIRMED:
        # The workflows stay recorded, and the next pass tries again.
        report["folded"] = False
        res.report["alerts"].append(
            {"contribution": cid, "alert": "a fork workflow that must not run could not be "
                                           f"disabled: {outcome.get('reason')}"})
        return
    if status == effects.FAILED and effect not in COUNTED_EFFECTS \
            and not outcome.get("wrote", True):
        # The CI start or the rerun failed before its fork token: nothing
        # was written, so the attempt is not spent and the next pass reads
        # again.
        report["folded"] = False
        return
    if status == effects.FAILED or (status == effects.STALE and effect in COUNTED_EFFECTS):
        # A counted effect whose record does not hold what it needs is
        # counted like a failed call: it ends in the human wait, never in a
        # silent loop.
        if effect in COUNTED_EFFECTS:
            c = _count_failed_call(c, by_id, res, now)
            report["github_failures"] = c["budget"]["github_failures"]["count"]
        elif effect == effects.CI_RERUN:
            # The next observation of the interrupted jobs takes
            # `rerun_interrupted_ci` again within `test_reruns`.
            _beside(c, "ci_rerun_recorded", by_id, res, now, ci_rerun=None)
        elif effect in CI_STARTS:
            # CI is started on a head once: a head whose start failed waits
            # for a run, then for a human (`require_head_ci`).
            _beside(c, "ci_bootstrap_recorded", by_id, res, now,
                    ci_bootstrap_head=outcome.get("head") or c["fork"].get("head_sha"))
            res.report["alerts"].append(
                {"contribution": cid,
                 "alert": f"CI could not be started on the development PR head: "
                          f"{outcome.get('reason')}"})
        report["folded"] = True
        return
    if status == effects.STALE:
        if effect == effects.CI_RERUN:
            _beside(c, "ci_rerun_recorded", by_id, res, now, ci_rerun=None)
        report["folded"] = effect == effects.CI_RERUN
        return
    if effect == effects.DEVELOPMENT_PR and status == effects.CONFIRMED:
        number, head = int(outcome["pr_number"]), outcome["head"]
        taken = _take_effect_row(
            c, ("open_development_pr",), cause_id=f"development-pr-{number}-{head}",
            facts={"development_pr_read_back"}, values={"fork.pr_number": number},
            details={"pr_number": number, "head": head, "adopted": bool(outcome.get("adopted")),
                     **(outcome.get("details") or {})}, **common)
    elif effect in CI_STARTS and status == effects.CONFIRMED:
        _beside(c, "ci_bootstrap_recorded", by_id, res, now, ci_bootstrap_head=outcome["head"])
        taken = "ci_bootstrap_recorded"
    elif effect == effects.DISABLE_WORKFLOWS and status == effects.CONFIRMED:
        report["disabled_workflows"] = outcome["disabled_workflows"]
        _beside(c, "workflows_to_disable_recorded", by_id, res, now,
                workflows_to_disable=outcome["workflows_to_disable"] or None)
        taken = "workflows_to_disable_recorded"
    elif effect == effects.CI_RERUN and status == effects.CONFIRMED:
        asked = c.get("ci_rerun") or {}
        _beside(c, "ci_rerun_recorded", by_id, res, now, ci_rerun=ci_rerun.recorded(
            outcome["head"], outcome["runs"], asked.get("evidence_id")))
        taken = "ci_rerun_recorded"
    elif effect == effects.UPSTREAM_BRANCH and status == effects.CONFIRMED:
        head = outcome["clean_head"]
        taken = _take_effect_row(
            c, ("confirm_clean_head",), cause_id=f"upstream-branch-{head}",
            facts={"clean_head_read_back"},
            values={"clean_head_sha": head, "clean_head_ci_since": now,
                    "clean_head_ci_dispatch": outcome["ci_dispatch"]},
            details={"head": head, "series_head": outcome.get("series_head"),
                     "written": bool(outcome.get("written")),
                     "ci_dispatch": outcome["ci_dispatch"]["reason"]}, **common)
    elif effect == effects.UPSTREAM_BRANCH and status == effects.REPAIR:
        # No CI verdict: the recorded evidence of the candidate head is kept.
        kept = c.get("last_ci_evidence_id")
        taken = _take_effect_row(
            c, ("return_for_repair",), cause_id=f"upstream-branch-r{c['revision']}",
            facts={"submission_needs_repair"}, values={"last_ci_evidence_id": kept},
            details={"reason": outcome.get("reason"), "kept_evidence_id": kept}, **common)
    elif effect == effects.UPSTREAM_BRANCH and status == effects.BLOCKED:
        taken = _take_effect_row(
            c, ("require_branch_intervention",), cause_id=f"upstream-branch-r{c['revision']}",
            facts={"upstream_branch_blocked"}, details={"reason": outcome.get("reason")},
            **common)
    elif effect == effects.SUBMISSION_PACKAGE and status == effects.CONFIRMED:
        comment = int(outcome["comment_id"])
        taken = _take_effect_row(
            c, ("confirm_submission_package",), cause_id=f"package-comment-{comment}",
            facts={"submission_package_read_back"},
            values={"handoff_request": {"command_id": f"package-comment-{comment}",
                                        "head": c["clean_head_sha"], "revision": c["revision"],
                                        "comment_url": outcome["comment_url"]}},
            details={"package_url": outcome["comment_url"], "head": c["clean_head_sha"],
                     "existing": bool(outcome.get("existing"))}, **common)
    elif effect == effects.SUBMISSION_PACKAGE and status == effects.MOVED:
        kept = c.get("last_ci_evidence_id")
        taken = _take_effect_row(
            c, ("return_for_repair",), cause_id=f"package-r{c['revision']}",
            facts={"submission_needs_repair"}, values={"last_ci_evidence_id": kept},
            details={"reason": outcome.get("reason"), "kept_evidence_id": kept}, **common)
    else:
        raise lifecycle.TransitionError(f"unknown outcome {status!r} of the effect {effect!r}")
    report["folded"] = taken is not None
    if taken:
        report["verb"] = taken


def _beside(c: dict, write: str, by_id: dict, res: TickResult, now: str, **fields: Any) -> dict:
    new = engine.record_beside(c, write, now=now, **fields)
    by_id[c["contribution_id"]] = new
    res.stage("contributions", new)
    return new


def _effect_waits(c: dict, inputs: Inputs, by_id: dict, res: TickResult, now: str,
                  policy: dict, evidence: dict) -> None:
    """The rows that end the wait for an effect of the controller without
    its read-back: `expire_submission_rewrite` when the artifact of the
    series the upstream branch is built from expired, and, once
    `github_failures` is spent, the row into the human wait of the state,
    or of the step of `handoff.preparing` that makes the effect
    (`exhaust_github_failures`)."""
    cid, state = c["contribution_id"], engine.state_key(c)
    if c.get("paused") or state not in lifecycle.LIFECYCLE:
        return
    common = {"by_id": by_id, "res": res, "now": now, "policy": policy}
    handoff_effect = effects.handoff_effect(c)
    if handoff_effect == effects.UPSTREAM_BRANCH and handoff.rewrite_expired(c, evidence,
                                                                             inputs.now):
        # The series the upstream branch would be built from is no longer
        # available: a fresh rewrite is due, never an endless wait.
        _take_effect_row(c, ("expire_submission_rewrite",),
                         cause_id=f"expired-{c.get('submission_rewrite_id')}",
                         facts={"submission_rewrite_expired"}, **common)
        return
    if not effects.calls_spent(c, policy):
        return
    calls = int(engine.github_failures(c)["count"])
    if state == lifecycle.SUBMISSION_PREPARING:
        if handoff_effect is None:
            # The rewrite and the tests make no call that is counted.
            return
        facts: set[str] = set()
    else:
        # The head the effect of this run read on the branch decides, as it
        # decided the effect; without one, the heads the tick read.
        made = inputs.effects.get(cid) or {}
        read = made.get("head") if made.get("effect") == effects.DEVELOPMENT_PR else None
        head = effects.pr_head_due(c, read) if read else pushed_head_without_pr(
            c, inputs.pushed_heads.get(cid), inputs.observed_dev_heads.get(cid))
        if head is None:
            return
        facts = {"development_pr_due"}
    taken = _take_effect_row(c, EFFECT_EXHAUSTIONS, cause_id=f"github-failures-r{c['revision']}",
                             facts=facts, details={"github_failures": calls}, **common)
    if taken:
        res.report["alerts"].append(
            {"contribution": cid,
             "alert": f"github_failures is spent without a read-back: {taken}"})


def _provisioned_fork(c: dict, outcome: dict) -> dict | None:
    """The fork the record names once `provision_fork` is taken, when the
    controller's own read of the fork and the development branch confirms
    the outcome; ``None`` otherwise. A record that names its fork (a request
    that returned by a refresh) keeps it, with its head and development PR:
    the read must find that repository and its branch. A new request gets
    the fork of its upstream with the branch at the base commit."""
    read, recorded = outcome.get("read") or {}, c.get("fork")
    names = {name.lower() for name in provisioning.fork_names(c)}
    if not isinstance(read.get("repository_id"), int) or not isinstance(read.get("head_sha"), str) \
            or (read.get("name") or "").lower() not in names \
            or read.get("parent_id") != c["upstream"]["repository_id"]:
        return None
    if recorded:
        return dict(recorded) if recorded.get("repository_id") == read["repository_id"] else None
    if read["head_sha"] != c["upstream"]["base_sha"]:
        return None
    return {"repository_id": read["repository_id"], "name": read["name"],
            "head_ref": branches.DEV_REF, "head_sha": read["head_sha"], "pr_number": None}


def _fold_provisioning(c: dict, outcome: dict, by_id: dict, res: TickResult,
                       now: str, policy: dict, *, blocked: bool = False,
                       others: Iterable[dict] = ()) -> None:
    """Fold the outcome of the provisioning pass of this run for the request
    it names: `provision_fork` once the fork and the branch are read back,
    `record_provisioning_failure` for a temporary failure within
    `github_failures` and `exhaust_github_failures` beyond it, and
    `require_provisioning_intervention` at once for a definite failure.
    An outcome that does not name the record's state, revision and base, or
    whose upstream could not be read in this tick, is reported and not
    folded: the next pass works on the request again."""
    cid, status = c["contribution_id"], outcome.get("status")
    report = {"contribution": cid, "status": status, "failure": outcome.get("failure")}
    if isinstance(outcome.get("reason"), str):
        # The bounded text of the error, reported only: never folded.
        report["reason"] = outcome["reason"]
    res.report["provisioning"].append(report)
    if blocked or engine.state_key(c) != "queued.provisioning" \
            or outcome.get("revision") != c["revision"] \
            or outcome.get("base_sha") != c["upstream"].get("base_sha") \
            or status not in provisioning.OUTCOMES:
        report["folded"] = False
        return
    tried = int(engine.github_failures(c)["count"]) + 1
    common = {"policy": policy, "now": now, "cause_id": f"provision-r{c['revision']}-{tried}"}
    failure = outcome.get("failure")
    fork = _provisioned_fork(c, outcome) if status == "provisioned" else None
    if status == "provisioned" and fork is None:
        # The pass reported the fork, and the controller's own read does not
        # confirm it: a temporary failure, tried again by the next pass.
        status, failure = "temporary", "readback"
        report |= {"status": status, "failure": failure}
    values: dict[str, Any] | None = None
    if status == "provisioned":
        verb, facts, values = "provision_fork", {"fork_and_ref_read_back"}, {
            "fork": fork, "workflows_to_disable": outcome.get("unregistered_unsafe") or None}
        details: dict[str, Any] = {"fork": fork["name"], "head": fork["head_sha"],
                                   "reused": bool(c.get("fork"))}
        if outcome.get("replaced_head"):
            # The head an earlier generation or request left on the branch,
            # which the pass moved to the base commit.
            details["replaced_head"] = outcome["replaced_head"]
        if outcome.get("unregistered_unsafe"):
            details["workflows_to_disable"] = outcome["unregistered_unsafe"]
    elif status == "temporary":
        failure = failure if failure in provisioning.TEMPORARY else "error"
        verb, facts = "record_provisioning_failure", {"provisioning_failed_temporarily"}
        details = {"failure": failure, "attempt": tried}
    else:
        # A definite failure, with its closed code and, for a fork that
        # clashes, what the pass read of it and which other contribution
        # uses it.
        failure = failure if failure in provisioning.FAILURES else "other"
        verb, facts = "require_provisioning_intervention", {"provisioning_blocked"}
        details = {"failure": failure}
        clash = provisioning.clean_clash(outcome.get("clash")) \
            if failure == "fork_mismatch" else None
        if clash:
            used = provisioning.fork_user(clash["fork"], cid, [*by_id.values(), *others]) \
                if clash.get("fork") else None
            if used:
                clash = provisioning.clean_clash(dict(clash, used_by=used)) or clash
            details["clash"] = clash
            details["why"] = provisioning.clash_why(clash, c["upstream"]["full_name"])
    match engine.dispatch(engine.try_apply_transition(
            c, verb, facts=facts, values=values, details=details, **common),
            ("decide", "_fold_provisioning")):
        case engine.Applied() as out:
            _stage(res, by_id, out)
            report["folded"] = True
        case engine.Take(verb="exhaust_github_failures"):
            # The temporary failures spent `github_failures`.
            match engine.dispatch(engine.try_apply_transition(
                    c, "exhaust_github_failures", facts=facts,
                    details={"failure": failure, "attempts": tried - 1}, **common),
                    ("decide", "_fold_provisioning")):
                case engine.Applied() as out:
                    _stage(res, by_id, out)
                    report["folded"] = True
                case engine.Skip(refused):
                    report["folded"] = False
                    res.report.setdefault("deferred", []).append(
                        {"contribution": cid, "why": refused.detail})
                case engine.Bug(refused):
                    raise engine.TransitionRefused(refused, ("decide", "_fold_provisioning"))
        case engine.Skip(refused):
            report["folded"] = False
            res.report.setdefault("deferred", []).append({"contribution": cid,
                                                          "why": refused.detail})
        case engine.Bug(refused):
            raise engine.TransitionRefused(refused, ("decide", "_fold_provisioning"))


def _command_target(decision, by_id: dict) -> str | None:
    """The contribution a command comment concerns, or ``None``: the one
    tracked by the issue the comment was posted on."""
    rec = intake.contribution_for_issue(by_id.values(), decision.receipt.get("issue_number"))
    return rec["contribution_id"] if rec else None


def _refusal(record: dict, cmd: Command, why: str) -> str:
    """The reply to a command the table refuses, in the words the command
    feedback recognizes for a pause or resume that has nothing to do."""
    if cmd.verb == "pause" and record.get("paused") and why == "contribution is paused":
        return "already paused"
    state = lifecycle.LIFECYCLE.get(engine.state_key(record))
    if cmd.verb == "resume" and not record.get("paused") and state is not None:
        if state.kind == "generation_end":
            return commands.PARKED_RESUME
        if state.kind == "terminal":
            return commands.ENDED_RESUME
        if state.kind != "human_wait":
            return "not paused"
    return why


PARTIAL_OVERRIDE = ("an admission override names both `class` and `paths`, or neither: the "
                    "override admits development only with a class and paths, so one of them "
                    "alone could never admit")


def admission_override(cmd: Command) -> dict | None:
    """The admission override a refresh from ``parked.idle`` records: its
    ``class`` and ``paths`` with the command's reason if it gives one, or ``None`` when it
    names neither. Raises ``ValueError`` when it names only one of them (the
    plan fold refuses such an override against every decision park, so
    each planning it starts would be wasted) and for an unsafe scope
    path."""
    if "class" not in cmd.args and "paths" not in cmd.args:
        return None
    if "class" not in cmd.args or "paths" not in cmd.args:
        raise ValueError(PARTIAL_OVERRIDE)
    paths = validate_scope_paths([g for g in cmd.args["paths"].split(",") if g])
    if not cmd.args["class"] or not paths:
        raise ValueError(PARTIAL_OVERRIDE)
    reason = {"reason": cmd.args["reason"]} if cmd.args.get("reason") else {}
    return {**reason, "class": cmd.args["class"], "paths": paths}


# The rows of a resume that request a write task: the only ones a scope
# grant (``paths``, ``operations``) applies to.
GRANT_VERBS = frozenset({"resume_development", "resume_upstream_revision"})
# Characters of a glob pattern, which a scope grant never holds.
_GLOB = frozenset("*?[]{}")


def scope_grant(rec: dict, cmd: Command, receipt: dict, now: str) -> dict | None:
    """The scope grant a resume of ``GRANT_VERBS`` records, or ``None`` when
    the command names neither ``paths`` nor ``operations`` (the engine then
    keeps the grant already recorded).

    The grant comes from the fields of a command of the command authority
    and from nothing else: no comment text, conversation item or upstream
    review sets it. ``paths`` are exact paths, joined to the scope of every
    write task the grant is in force for; ``operations`` are the history
    operations those tasks may use in addition to their own (``rewrite``
    for a revision of the upstream PR). A grant replaces the recorded one,
    so ``operations=append`` withdraws a granted ``rewrite``. Raises
    ``ValueError`` for a glob or an unsafe path, and when the paths would
    leave the scope of the task larger than ``SCOPE_PATHS_MAX``."""
    if "paths" not in cmd.args and "operations" not in cmd.args:
        return None
    paths = list(dict.fromkeys(p for p in (cmd.args.get("paths") or "").split(",") if p))
    globbed = [p for p in paths if _GLOB & set(p)]
    if globbed:
        raise ValueError(f"`paths` of a resume names exact paths, never a pattern: "
                         f"{', '.join(globbed[:3])}")
    if paths:
        validate_scope_paths(paths)
        validate_scope_paths(list(dict.fromkeys([*(rec.get("scope_paths") or []), *paths])))
    operations = sorted(set((cmd.args.get("operations") or "").split(",")) - {""})
    return {"command_id": receipt["command_id"], "actor": receipt["actor"],
            "granted_at": now, "revision": rec["revision"],
            "paths": paths, "operations": operations,
            **({"reason": cmd.args["reason"]} if cmd.args.get("reason") else {})}


def tracked_pull_problem(rec: dict, pull: dict | None) -> str | None:
    """Why the pull request a `/upstreaming track` names cannot be tracked,
    or ``None``: ``pull`` is what the collector read for the command
    (``collect.tracked_pulls``). It was read, in the upstream repository the
    record is bound to, and it is open or merged: a pull request closed
    without a merge accounts for nothing."""
    if pull is None:
        return ("the pull request was not read in this tick; post the command again: "
                f"`{commands.TRACK_FORM}`")
    if pull.get("error"):
        return str(pull["error"])
    bound = rec["upstream"].get("repository_id")
    if bound is not None and pull.get("base_repository_id") != bound:
        return (f"pull request #{pull['number']} is not against the recorded upstream repository "
                f"`{rec['upstream']['full_name']}`")
    if pull.get("state") != "open" and not pull.get("merged"):
        return (f"pull request #{pull['number']} of `{rec['upstream']['full_name']}` is closed "
                "without a merge; name one that is open or merged")
    return None


def tracked_pull_on_fork(rec: dict, pull: dict) -> bool:
    """Whether the pull request a `/upstreaming track` names is one the
    pipeline can work on: its head is the upstream branch (`riscv64`) of the
    contribution fork, the one branch the pipeline writes, its base is the
    base branch of the contribution, and the record holds what upstream
    review works with (the bound upstream, the plan, the fork), which one
    parked before development lacks. The contribution then follows it in
    upstream review (``track_fork_pr``); any other pull request is tracked
    for accounting only (``track_upstream_pr``)."""
    fork = (rec.get("fork") or {}).get("repository_id")
    return fork is not None and pull.get("head_repository_id") == fork \
        and pull.get("head_ref") == branches.UPSTREAM_REF \
        and pull.get("base_ref") == rec["upstream"].get("base_ref") \
        and not any(lifecycle.INVARIANTS[name].check(rec) for name in ("bound", "plan", "fork"))


# The rows a `/upstreaming track` takes.
TRACK_VERBS = frozenset({"track_upstream_pr", "track_fork_pr"})


def tracked_upstream_pr(pull: dict, actor: dict) -> dict:
    """The ``upstream_pr`` that a row of ``TRACK_VERBS`` records for
    ``pull``, registered by the author of the command."""
    return {"id": int(pull["id"]), "number": int(pull["number"]), "url": str(pull["url"]),
            "head_repository_id": int(pull["head_repository_id"]), "head_ref": pull["head_ref"],
            "head_sha": pull["head_sha"], "base_ref": pull["base_ref"],
            "registered_by": {"id": int(actor["id"]), "login": str(actor["login"])}}


def _command_values(rec: dict, verb: str, cmd: Command, receipt: dict,
                    policy: dict, now: str, tracked_pull: dict | None = None) -> dict:
    """The values of the fields a command's row sets that the engine cannot
    derive: the refresh a refresh records, the admission override of a
    restart, the scope grant of a resume, the approval of a submission, and
    the pull request a track names."""
    if verb in TRACK_VERBS:
        return {"upstream_pr": tracked_upstream_pr(tracked_pull, receipt["actor"])}
    if verb in GRANT_VERBS:
        grant = scope_grant(rec, cmd, receipt, now)
        return {"scope_grant": grant} if grant is not None else {}
    if verb == "restart_generation":
        return {"admission_override": admission_override(cmd)}
    if verb == "submit_upstream":
        return {"handoff_approval": handoff.approval(
            rec, command_id=receipt["command_id"], actor=receipt["actor"], head=cmd.args["head"])}
    if verb != "refresh_planning":
        return {}
    fork = rec.get("fork") or {}
    return {"refresh": {"command_id": receipt["command_id"], "reason": cmd.args.get("reason") or "",
                        "from_phase": rec["phase"], "head_sha": fork.get("head_sha"),
                        "pr_number": fork.get("pr_number")}}


# Optional command fields, and the guards or verbs that read them. A field a
# command gives that the transition it takes does not read is refused.
_HEAD_GUARDS = frozenset({"exact candidate head", "exact clean head"})


def _unread_field(cmd: Command, verb: str, state: str) -> str | None:
    """Why the command gives a field the transition ``verb`` does not read."""
    if cmd.verb == "resume" and ("paths" in cmd.args or "operations" in cmd.args):
        if verb not in GRANT_VERBS:
            return (f"`paths` and `operations` apply only to a resume that requests a write "
                    f"task (`{'`, `'.join(sorted(GRANT_VERBS))}`), not to `{verb}` in "
                    f"`{state}`")
    elif ("class" in cmd.args or "paths" in cmd.args) and verb != "restart_generation":
        return ("`class` and `paths` apply only to a refresh from `parked.idle` that starts a "
                "new generation")
    if "branch" in cmd.args and verb != "restart_generation":
        return ("`branch` applies only to a refresh from `parked.idle` that starts a new "
                "generation")
    transition, _target = engine.resolve(state, verb)
    if "head" in cmd.args and not _HEAD_GUARDS & set(transition.guard):
        return f"`head` does not apply to `/upstreaming {cmd.verb}` in `{state}`"
    return None


# The pending actions with which the controller leaves a record in
# `queued.waiting_human`, each with the counter it names: temporary failures
# of the provisioning pass that spent `github_failures`, a definite failure
# of it, and an upstream that could not be read: a missing or renamed base branch,
# and failed reads.
PROVISIONING_WAITS = frozenset({(lifecycle.PROVISIONING_EXHAUSTED, "github_failures"),
                                (lifecycle.PROVISIONING_FAILED, None),
                                (lifecycle.BASE_BRANCH_UNAVAILABLE, "github_failures"),
                                (lifecycle.BASE_BRANCH_UNAVAILABLE, None),
                                (lifecycle.UPSTREAM_UNAVAILABLE, "github_failures")})


def _command_facts(rec: dict, cmd: Command, upstream_pr: dict | None = None,
                   branch_pulls: list[str] | None = None,
                   tracked_pull: dict | None = None) -> frozenset[str]:
    """The facts a command establishes by itself, or with the upstream PR the
    observation of this tick read. A human `/upstreaming resume` of a
    provisioning wait the controller entered is the human's assertion that
    the prerequisite is corrected. A resume after `pr_closed_unmerged` needs
    the upstream PR observed open again or merged (the observation of
    `upstream_review.waiting_ci_or_review` then records the merge), a refresh from
    `parked.idle` of a record that names an upstream PR needs it observed
    closed or merged, and a refresh of `handoff.waiting_human` needs no pull
    request observed open from `riscv64` (``branch_pulls`` read and empty).
    A track needs the pull request it names read, open or merged
    (``tracked_pull_problem``), and takes the row of what the pipeline can
    do with it (``tracked_pull_on_fork``)."""
    pending = rec.get("pending_human_action") or {}
    state = engine.state_key(rec)
    if cmd.verb == "track":
        if tracked_pull_problem(rec, tracked_pull):
            return frozenset()
        return frozenset({"tracked_pull_read", "tracked_pull_on_fork"
                          if tracked_pull_on_fork(rec, tracked_pull) else "tracked_pull_elsewhere"})
    if cmd.verb == "refresh" and state == "handoff.waiting_human" and branch_pulls == []:
        return frozenset({"upstream_branch_free"})
    if cmd.verb == "resume" and state == "queued.waiting_human" \
            and (pending.get("kind"), pending.get("counter")) in PROVISIONING_WAITS:
        return frozenset({"prerequisite_corrected"})
    if upstream_pr is not None:
        is_open = upstream_pr.get("state") == "open" and not upstream_pr.get("merged")
        if cmd.verb == "resume" \
                and state in ("upstream_review.waiting_human", lifecycle.TRACKING_WAIT) \
                and (is_open or upstream_pr.get("merged")):
            return frozenset({"upstream_pr_open_or_merged"})
        if cmd.verb == "refresh" and state == "parked.idle" and not is_open:
            return frozenset({"upstream_pr_not_open"})
    return frozenset()


@dataclass(frozen=True)
class Rejected:
    """The reply to a command that takes no row (``engine.Reply``), or that
    is not the table's; ``kind`` is the refusal of the table's rows."""

    reason: str
    kind: engine.Refusal | None = None


class _NotTaken(ValueError):
    """A command the table admits but the controller does not take: a field
    the row does not read, a held command, or a value it cannot use."""


def _apply_table_command(rec: dict, cmd: Command, receipt: dict,
                         policy: dict, now: str,
                         upstream_pr: dict | None = None,
                         branch_pulls: list[str] | None = None,
                         tracked_pull: dict | None = None) -> engine.Applied | Rejected:
    """Apply a command to a record in a table state, as the table defines it:
    the one row the command takes now (``engine.try_apply_command``), or the
    reply that names why none is taken."""
    facts = _command_facts(rec, cmd, upstream_pr, branch_pulls, tracked_pull)

    def prepare(verb: str) -> dict:
        unread = _unread_field(cmd, verb, engine.state_key(rec))
        if unread:
            raise _NotTaken(unread)
        if cmd.verb in engine.HELD_COMMANDS:
            raise _NotTaken(engine.HELD_COMMANDS[cmd.verb])
        try:
            values = _command_values(rec, verb, cmd, receipt, policy, now, tracked_pull)
        except ValueError as error:
            raise _NotTaken(str(error)) from None
        details = {}
        pending = (rec.get("pending_human_action") or {}).get("kind")
        if verb == "resume_pause" and pending:
            # A resume clears the flag only; the reply names the wait that remains.
            details["pending_human_action"] = pending
        if verb == "abandon" and cmd.args.get("reason"):
            # The table records `terminal_reason=abandoned`; the event keeps
            # the reason the human gave, if any.
            details["reason"] = cmd.args["reason"]
        if values.get("admission_override"):
            details["admission_override"] = values["admission_override"]
        if values.get("scope_grant"):
            details["scope_grant"] = values["scope_grant"]
        if verb in TRACK_VERBS:
            # What is tracked, in place of what, and why the human said so.
            details.update({"pr_number": tracked_pull["number"], "url": tracked_pull["url"],
                            "head": tracked_pull["head_sha"],
                            "pr_state": "merged" if tracked_pull["merged"] else "open",
                            "author": tracked_pull["author"]})
            if (rec.get("upstream_pr") or {}).get("number") not in (None, tracked_pull["number"]):
                details["replaces_pr_number"] = rec["upstream_pr"]["number"]
            if cmd.args.get("reason"):
                details["reason"] = cmd.args["reason"]
        return {"values": values, "details": details}

    try:
        outcome = engine.try_apply_command(
            rec, cmd, policy=policy, now=now,
            facts=facts, prepare=prepare, cause_id=receipt["command_id"],
            actor=receipt["actor"])
    except _NotTaken as error:
        return Rejected(str(error))
    match engine.dispatch(outcome, ("decide", "_apply_table_command"), "command"):
        case engine.Applied() as out:
            return out
        case engine.Reply(refused):
            why = _refusal(rec, cmd, refused.detail)
            if cmd.verb == "track" and engine.refusal_kind(refused) == engine.Refusal.FACT_MISSING:
                # The reply names what is wrong with the pull request.
                why = tracked_pull_problem(rec, tracked_pull) or why
            if branch_pulls and lifecycle.UPSTREAM_BRANCH_FREE in why:
                # The refusal names the pull requests a person closes first.
                why += f" (open: {', '.join(branch_pulls[:5])})"
            return Rejected(why, engine.refusal_kind(refused))


def apply_command(rec: dict, cmd: Command, receipt: dict, *, policy: dict,
                  now: str, upstream_pr: dict | None = None,
                  branch_pulls: list[str] | None = None,
                  tracked_pull: dict | None = None) -> engine.Applied | Rejected:
    """Apply an authenticated command to the record it concerns: through the
    transition engine where the table defines it (``engine.takes_command``);
    the intake command ``authorize-followup`` otherwise. ``upstream_pr`` is
    the upstream PR as the observation of this tick read it, if it did, and
    ``branch_pulls`` the open pull requests from `riscv64` it read;
    ``tracked_pull`` is the pull request a track names, as the collector
    read it."""
    if engine.takes_command(rec, cmd.verb):
        return _apply_table_command(rec, cmd, receipt, policy, now, upstream_pr, branch_pulls,
                                    tracked_pull)
    return authorize_followup(rec, cmd, command_id=receipt["command_id"], now=now)


# The command that is not the table's: ``authorize-followup`` on a merged
# contribution records an event; intake creates the new identity.
FOLLOWUP_COMMANDS = frozenset({"authorize-followup"})


def authorize_followup(record: dict, cmd: Command, *, command_id: str,
                       now: str) -> engine.Applied | Rejected:
    """Apply an authenticated command the engine does not take: only
    ``authorize-followup`` on a merged contribution, which records an event
    and leaves the record intact. Any other command is rejected with the
    states it applies in. Actor authority, replay and digest checks happen in
    ``intake.accept_command`` before this is called."""
    def reject(reason: str) -> Rejected:
        return Rejected(reason)

    if cmd.contribution is not None and cmd.contribution != record["contribution_id"]:
        return reject("command names another contribution than this issue's")
    if cmd.verb not in FOLLOWUP_COMMANDS:
        return reject(engine.not_applicable(cmd.verb, engine.state_key(record)))
    rev = cmd.revision if cmd.revision is not None else record["revision"]
    if rev > record["revision"]:
        return reject("revision is not a known revision")
    if rev != record["revision"]:
        return reject(f"stale revision {rev}, current is {record['revision']}")
    if record["phase"] not in ("release_wait", "released"):
        return reject("follow-ups need a merged contribution")
    rec = dict(record, updated_at=now)
    schemas.validate("contribution", rec)
    return engine.Applied(rec, lifecycle._event(
        record, rec, "command:authorize-followup", "command", command_id, now, False),
        "command:authorize-followup")


def _apply(cmd: Command, receipt: dict, by_id: dict, inputs: Inputs,
           res: TickResult, now: str, policy: dict, evidence: dict[str, dict]) -> dict:
    # The contribution is the one tracked by the issue the comment was posted on.
    rec = intake.contribution_for_issue(by_id.values(), receipt["issue_number"])
    if rec is None:
        return dict(receipt, result="rejected", reason="this issue tracks no contribution")
    if cmd.contribution is not None and cmd.contribution != rec["contribution_id"]:
        return dict(receipt, result="rejected",
                    reason=f"command names {cmd.contribution}, but this issue tracks {rec['contribution_id']}")
    receipt = dict(receipt, contribution_id=rec["contribution_id"],
                   revision=cmd.revision if cmd.revision is not None else rec["revision"])
    # A refusal of the table is a `Rejected` reply, and so is a command value
    # the row cannot use (`engine.CommandRefused`); any other error raised
    # here is a programming error, a processing error of the contribution.
    try:
        tracked = inputs.tracked_pulls.get(
            collect.tracked_pull_key(receipt["issue_number"], cmd)) if cmd.verb == "track" else None
        out = apply_command(rec, cmd, receipt, policy=policy, now=now,
                            upstream_pr=inputs.upstream_pr_observations.get(rec["contribution_id"]),
                            branch_pulls=inputs.upstream_branch_pulls.get(rec["contribution_id"]),
                            tracked_pull=tracked)
    except engine.CommandRefused as e:
        return dict(receipt, result="rejected", reason=str(e))
    if isinstance(out, Rejected):
        if out.kind in (engine.Refusal.SOURCE_INVALID, engine.Refusal.TARGET_INVALID):
            # The record breaks the requirements of its state, or the row
            # would leave it so: the command is answered and an alert raised.
            res.report["alerts"].append({"contribution": rec["contribution_id"],
                                         "alert": f"/upstreaming {cmd.verb}: {out.reason}"})
        return dict(receipt, result="rejected", reason=out.reason)
    moved = out.record
    by_id[rec["contribution_id"]] = moved
    res.stage("contributions", moved)
    if out.event:
        res.stage("events", out.event)
    return receipt
