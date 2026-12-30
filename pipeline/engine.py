# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The transition engine: the one write path of the contribution lifecycle.

``try_apply_transition(record, verb, ...)`` takes a contribution record and a
verb of the lifecycle table (``lifecycle.LIFECYCLE``, ``RULES`` and ``FLAGS``)
and returns either ``Applied`` (the new record with the semantic event to
persist) or ``Refused``, one of a closed set of refusals (``Refusal``), with
the record untouched and nothing emitted. It is the only public way to take a
row: it evaluates the row's preconditions with the pure ``preconditions``
and, only when they hold, applies the row (the private ``_apply_transition``).
A row whose preconditions always hold (the guard ``always``) always applies.
Every caller handles every kind of refusal explicitly: ``HANDLING`` declares
what each call site does with each kind, ``dispatch`` returns it, and a test
checks the table and the call sites. The transition does exactly what the
table row states and nothing else:

* it resolves the verb from the record's state (``phase.activity``), from a
  flag setter or from a flag clearer;
* it evaluates every guard of the row through the named predicate registered
  for it in ``PREDICATES``, and applies the mask of a set flag;
* it applies the row's ``Effects`` (fields set and cleared, the requested
  task, the revision and generation), charges the row's budgets and starts
  again the one counter a resume names;
* it emits the event, whose kind is the verb.

A guard is either a *record* predicate, decided from the record, the policy,
the time and the command, or a *fact*: something only the caller can observe
(a CI verdict, a receipt, a read-back). The caller asserts a fact by
name; a fact that is not asserted does not hold, so a transition is refused
unless every guard is established. The engine never performs remote effects.

``PIPELINE_VERBS`` lists the verbs that pipeline code takes through this
engine, with the module that takes each. Every other verb of the table is in
``UNWIRED_VERBS``: the engine applies it, but no pipeline code takes it,
because an open decision blocks it (``OPEN_DECISIONS`` names the entry of the
known-gaps page for each). The two sets partition the table, so the share of
the table the pipeline obeys is measurable. No other module assigns a field
that an effect of the table names (``FENCED_FIELDS``); what pipeline code
records beside a row goes through ``record_beside``.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from typing import Any, Callable

from pipeline import branches, ci_evidence, intake, schemas
from pipeline import lifecycle as lc
from pipeline.commands import Command

# The fields only this module assigns: the state, the flag, the revision and
# the generation, the requested task, and every field an effect of the table
# names (by its top-level name). Pipeline code changes them through
# ``try_apply_transition``, or beside a row through ``record_beside``.
STATE_FIELDS = ("phase", "activity", "paused", "revision", "generation")


def _effect_fields() -> tuple[str, ...]:
    names: list[str] = []
    transitions = [e.transition for e in lc.table_edges()]
    for flag in lc.FLAGS.values():
        transitions += [t for _verb, t in flag.transitions()]
    for t in transitions:
        if t.effects is not None:
            for entry in (*t.effects.sets, *t.effects.clears):
                names.append(lc._field_name(entry).split(".")[0])
    record_fields = schemas._validator("contribution").schema["properties"]
    return tuple(dict.fromkeys(n for n in names if n in record_fields))


FENCED_FIELDS = tuple(dict.fromkeys((*STATE_FIELDS, "active_task", *_effect_fields())))

TransitionError = lc.TransitionError


class Refusal(StrEnum):
    """Why a row is not taken: a closed set. Every precondition of a row
    refuses with exactly one of these, whatever its wording."""

    NOT_APPLICABLE = "not_applicable"      # no row for this verb in this state
    PAUSED = "paused"                      # the mask of the paused flag, or "not paused"
    COMMAND_MISMATCH = "command_mismatch"  # wrong revision or head, no reason
    FENCED = "fenced"                      # a requested task
    BUDGET_EXHAUSTED = "budget_exhausted"  # a "remains" guard is false
    FACT_MISSING = "fact_missing"          # a fact the row needs was not asserted
    GUARD_UNMET = "guard_unmet"            # another record predicate of the row is false
    SOURCE_INVALID = "source_invalid"      # the record violates the requirements of its state
    TARGET_INVALID = "target_invalid"      # the record after the row fails its schema or state


@dataclass(frozen=True)
class Ok:
    """The preconditions of ``verb`` hold: it leads to ``target``."""

    verb: str
    target: str


@dataclass(frozen=True)
class Refused:
    """``verb`` is not taken: the kind, the guard (or requirement) that does
    not hold, and why. The record is untouched and nothing is emitted."""

    kind: Refusal
    verb: str | None
    guard: str | None
    detail: str

    def __str__(self) -> str:
        return self.detail


@dataclass(frozen=True)
class Refusals:
    """No candidate of ``try_apply_one_of`` is taken: one refusal each."""

    refused: tuple[Refused, ...]

    @property
    def detail(self) -> str:
        return "; ".join(dict.fromkeys(r.detail for r in self.refused)) or "no row applies"

    def kinds(self) -> frozenset[Refusal]:
        return frozenset(r.kind for r in self.refused)

    def __str__(self) -> str:
        return self.detail


@dataclass
class Applied:
    """A row taken: the new record and the event to persist."""

    record: dict[str, Any]
    event: dict[str, Any]
    verb: str
    # Budgets charged whose counter lives outside the record; the caller
    # persists them.
    charged: tuple[str, ...] = ()
    # The counter a resume started again: {"counter", "count"}.
    restarted: dict[str, Any] | None = None


class CommandRefused(lc.TransitionError):
    """A command whose value the table's row cannot use (an invalid target
    branch): the reply is a rejection. Any other ``TransitionError`` raised
    while a command is applied is a programming error."""


class TransitionRefused(lc.TransitionError):
    """A refusal whose disposition at its call site is ``Bug``: the caller
    raises it, and the tick pauses the contribution for a processing error."""

    def __init__(self, refused: Refused | Refusals, site: tuple[str, str] | None = None):
        self.refused = refused
        where = f" at {site[0]}.{site[1]}" if site else ""
        kind = refused.kind if isinstance(refused, Refused) else \
            ", ".join(sorted(refused.kinds()))
        verb = refused.verb if isinstance(refused, Refused) else \
            ", ".join(r.verb or "?" for r in refused.refused)
        super().__init__(f"{verb} refused ({kind}){where}: {refused.detail}")


@dataclass
class Context:
    """Everything a guard may read."""

    record: dict[str, Any]
    state: str
    policy: dict[str, Any]
    now: str
    command: Command | None = None
    facts: frozenset[str] = frozenset()
    counts: dict[str, int] = field(default_factory=dict)
    # The evidence record ``last_ci_evidence_id`` names, supplied by the
    # caller from the store: the failing CI job of the head is decided from it.
    ci_evidence: dict[str, Any] | None = None

    @property
    def cluster(self) -> str | None:
        """The failing CI job recorded for the head, or ``None``."""
        return recorded_failing_job(self.record, self.ci_evidence)[1]


def state_key(record: dict) -> str:
    """The table key of the state a record is in."""
    return f"{record['phase']}.{record['activity']}"


# --------------------------------------------------------------------------
# Guards


@dataclass(frozen=True)
class Predicate:
    """A named guard. ``check`` returns ``None`` when the guard holds and the
    reason it does not otherwise. A ``fact`` predicate holds when the caller
    asserts its name. ``refusal`` is the kind of refusal it gives when it
    does not hold."""

    name: str
    kind: str
    check: Callable[[Context], str | None]
    refusal: Refusal = Refusal.GUARD_UNMET


PREDICATES: dict[str, Predicate] = {}

# The refusal of each record predicate that is not ``GUARD_UNMET``, by its
# name; every fact predicate refuses with ``FACT_MISSING``, and every budget
# that "remains" with ``BUDGET_EXHAUSTED``.
PREDICATE_REFUSALS: dict[str, Refusal] = {
    "exact_revision": Refusal.COMMAND_MISMATCH,
    "any_revision": Refusal.COMMAND_MISMATCH,
    "exact_candidate_head": Refusal.COMMAND_MISMATCH,
    "exact_clean_head": Refusal.COMMAND_MISMATCH,
    "not_paused": Refusal.PAUSED,
    "pause_allowed": Refusal.PAUSED,
    "no_requested_task": Refusal.FENCED,
    "no_task_requested": Refusal.FENCED,
    "task_retry_remains": Refusal.BUDGET_EXHAUSTED,
}


def _refusal_of(name: str, kind: str) -> Refusal:
    if kind == "fact":
        return Refusal.FACT_MISSING
    if name in PREDICATE_REFUSALS:
        return PREDICATE_REFUSALS[name]
    if name.endswith("_remains"):
        return Refusal.BUDGET_EXHAUSTED
    return Refusal.GUARD_UNMET


def _register(guard: str, name: str, kind: str, check: Callable[[Context], str | None]) -> None:
    if guard in PREDICATES:
        raise ValueError(f"guard {guard!r} is registered twice")
    if any(p.name == name for p in PREDICATES.values()):
        raise ValueError(f"predicate name {name!r} is registered twice")
    PREDICATES[guard] = Predicate(name, kind, check, _refusal_of(name, kind))


def _record(guard: str, name: str):
    def decorate(fn: Callable[[Context], str | None]):
        _register(guard, name, "record", fn)
        return fn
    return decorate


def _asserted(ctx: Context, name: str) -> bool:
    return name in ctx.facts


def _fact(guard: str, name: str) -> None:
    _register(guard, name, "fact",
              lambda ctx: None if _asserted(ctx, name) else f"not established: {guard}")


def is_paused(record: dict) -> bool:
    """Whether the stop flag is set."""
    return bool(record.get("paused"))


def _command_revision(ctx: Context) -> int | None:
    return ctx.command.revision if ctx.command is not None else None


def _command_arg(ctx: Context, name: str) -> str | None:
    return ctx.command.args.get(name) if ctx.command is not None else None


@_record(lc.ALWAYS, "always")
def _always(ctx: Context) -> str | None:
    return None


@_record(lc.EXACT_REVISION, "exact_revision")
def _exact_revision(ctx: Context) -> str | None:
    revision, current = _command_revision(ctx), ctx.record["revision"]
    if revision is None:
        return "the command must name the current revision"
    if revision > current:
        return "revision is not a known revision"
    if revision != current:
        return f"stale revision {revision}, current is {current}"
    return None


@_record(lc.ANY_REVISION, "any_revision")
def _any_revision(ctx: Context) -> str | None:
    revision = _command_revision(ctx)
    if revision is not None and revision > ctx.record["revision"]:
        return "revision is not a known revision"
    return None


@_record(lc.NOT_PAUSED, "not_paused")
def _not_paused(ctx: Context) -> str | None:
    return "contribution is paused" if is_paused(ctx.record) else None


@_record(lc.UPSTREAM_BOUND, "upstream_bound")
def _upstream_bound(ctx: Context) -> str | None:
    upstream = ctx.record.get("upstream") or {}
    missing = [k for k in ("repository_id", "base_ref", "base_sha") if upstream.get(k) is None]
    if not missing:
        return None
    return "upstream identity and base not bound: " + ", ".join(f"upstream.{k}" for k in missing)


@_record("paused", "paused")
def _paused(ctx: Context) -> str | None:
    return None if ctx.record.get("paused") else "not paused"


# The prefixes of `paused_reason` of the controller's stop after an error:
# a processing error, and a loaded record that breaks an invariant of its
# state with no row to heal it.
ERROR_PAUSE_PREFIXES = ("processing_error:", "invariant_violation:")


def paused_for_error(record: dict) -> bool:
    """Whether the controller paused the record after a processing error."""
    return bool(record.get("paused")) and record.get("paused_by") == "controller" \
        and str(record.get("paused_reason") or "").startswith(ERROR_PAUSE_PREFIXES)


@_record(lc.PAUSED_FOR_ERROR, "paused_for_error")
def _paused_for_error(ctx: Context) -> str | None:
    return None if paused_for_error(ctx.record) else \
        "not paused by the controller after a processing error"


@_record(lc.PAUSE_ALLOWED, "pause_allowed")
def _pause_allowed(ctx: Context) -> str | None:
    if not ctx.record.get("paused") or ctx.record.get("paused_by") == "controller":
        return None
    return "contribution is paused"


@_record("not terminal", "not_terminal")
def _not_terminal(ctx: Context) -> str | None:
    state = lc.LIFECYCLE.get(ctx.state)
    return f"contribution is terminal ({ctx.state})" if state and state.kind == "terminal" else None


def _no_task(ctx: Context) -> str | None:
    return "A task is requested" if ctx.record.get("active_task") else None


_record(lc.NO_TASK, "no_requested_task")(_no_task)
_record("no task requested", "no_task_requested")(_no_task)


@_record("development PR and head recorded", "development_pr_recorded")
def _development_pr_recorded(ctx: Context) -> str | None:
    return lc.dev_pr_problem(ctx.record)


def _step_guard(guard: str, name: str, step: str, *, task: bool | None = None):
    """Register the guard of a step of `handoff.preparing`: the first step
    that is not done for the record is ``step`` and, for the rewrite, its
    task is requested (``task``) or not."""
    def check(ctx: Context) -> str | None:
        current = lc.submission_step(ctx.record)
        if current != step:
            return f"the step that is due is {current}, not {step}"
        if task is not None and bool(ctx.record.get("active_task")) != task:
            return "A task is requested" if not task else "no task is requested"
        return None
    _record(guard, name)(check)


_step_guard(lc.REWRITE_DUE, "submission_rewrite_due", lc.STEP_REWRITE, task=False)
_step_guard(lc.REWRITE_REQUESTED, "submission_rewrite_requested", lc.STEP_REWRITE, task=True)
_step_guard(lc.UPSTREAM_BRANCH_DUE, "upstream_branch_due", lc.STEP_UPSTREAM_BRANCH)
_step_guard(lc.CLEAN_HEAD_TESTS_DUE, "clean_head_tests_due", lc.STEP_TESTS)
_step_guard(lc.PACKAGE_DUE, "submission_package_due", lc.STEP_PACKAGE)


@_record(lc.REWRITE_ACCEPTED, "submission_rewrite_accepted")
def _rewrite_accepted(ctx: Context) -> str | None:
    return None if ctx.record.get("submission_rewrite_id") else "no submission rewrite is accepted"


def _utc(t: datetime) -> datetime:
    """``t`` in UTC; a naive value is read as UTC."""
    return t.replace(tzinfo=timezone.utc) if t.tzinfo is None else t.astimezone(timezone.utc)


def business_days_between(start: datetime, end: datetime) -> int:
    """Whole business days (Monday to Friday) elapsed from ``start`` to
    ``end``: a day counts when it ends on a weekday (UTC). Both are read in
    UTC, whatever offset they carry."""
    start, end = _utc(start), _utc(end)
    days, t = 0, start
    while t + timedelta(days=1) <= end:
        t += timedelta(days=1)
        if t.weekday() < 5:
            days += 1
    return days


@_record("at least `human_sla_business_days.reminder` business days since the request or the "
         "last reminder", "reminder_due")
def _reminder_due(ctx: Context) -> str | None:
    pending = ctx.record.get("pending_human_action")
    if not pending:
        return "no pending human action"
    since = datetime.fromisoformat(pending.get("reminded_at") or pending["requested_at"])
    limit = int(lc.policy_value(ctx.policy, lc.REMINDER_KEY))
    if business_days_between(since, datetime.fromisoformat(ctx.now)) >= limit:
        return None
    return "the reminder is not due"


UNKNOWN_EVIDENCE = "the CI evidence named by last_ci_evidence_id is not supplied"


def evidence_head(record: dict) -> str | None:
    """The head the recorded CI evidence must be for: the upstream PR head in
    upstream review, the fork head otherwise."""
    if record.get("upstream_pr"):
        return record["upstream_pr"].get("head_sha")
    return (record.get("fork") or {}).get("head_sha")


def recorded_failing_job(record: dict, evidence: dict | None) -> tuple[bool, str | None]:
    """Whether the failing CI job of the head is known, and its name.

    It is decided from the evidence at ``last_ci_evidence_id`` alone
    (``ci_evidence.failing_job``): none without recorded evidence; unknown
    when the caller does not supply that evidence, so a guard that reads it
    fails closed."""
    evidence_id = record.get("last_ci_evidence_id")
    if not evidence_id:
        return True, None
    if not evidence or evidence.get("evidence_id") != evidence_id:
        return False, None
    return True, ci_evidence.failing_job(evidence, evidence_head(record))


@_record(lc.FAILING_JOB, "failing_job_recorded")
def _failing_job(ctx: Context) -> str | None:
    known, job = recorded_failing_job(ctx.record, ctx.ci_evidence)
    if not known:
        return UNKNOWN_EVIDENCE
    return None if job else "no failing CI job is recorded for the head"


@_record(lc.NO_FAILING_JOB, "no_failing_job_recorded")
def _no_failing_job(ctx: Context) -> str | None:
    known, job = recorded_failing_job(ctx.record, ctx.ci_evidence)
    if not known:
        return UNKNOWN_EVIDENCE
    return "a failing CI job is recorded for the head" if job else None


def carried_feedback(record: dict) -> list[str]:
    """The pending feedback the requested task carries: the ids present when
    it was allocated."""
    task = record.get("active_task")
    if task and task.get("feedback_evidence_ids"):
        return list(task["feedback_evidence_ids"])
    return []


@_record(lc.NO_PENDING_FEEDBACK, "no_pending_actionable_feedback")
def _no_pending_feedback(ctx: Context) -> str | None:
    pending = ctx.record.get("pending_feedback_evidence_ids") or []
    return f"actionable feedback is pending: {', '.join(pending[:4])}" if pending else None


@_record(lc.FEEDBACK_OR_UNMET, "pending_feedback_or_unmet_series_requirements")
def _feedback_or_unmet(ctx: Context) -> str | None:
    if ctx.record.get("pending_feedback_evidence_ids") or _asserted(ctx, "series_requirements_unmet"):
        return None
    return "no actionable feedback is pending and every series requirement is met"


@_record(lc.TASK_WITHOUT_FEEDBACK, "task_without_feedback")
def _task_without_feedback(ctx: Context) -> str | None:
    return "the task carries feedback" if carried_feedback(ctx.record) else None


@_record(lc.TASK_WITH_FEEDBACK, "task_with_feedback")
def _task_with_feedback(ctx: Context) -> str | None:
    return None if carried_feedback(ctx.record) else "the task carries no feedback"


@_record("no plan", "no_plan")
def _no_plan(ctx: Context) -> str | None:
    return "a plan is recorded" if ctx.record.get("plan_evidence_id") else None


@_record(lc.NO_REFRESH, "no_refresh")
def _no_refresh(ctx: Context) -> str | None:
    return "a refresh is recorded" if ctx.record.get("refresh") else None


@_record("no admission_override recorded", "no_admission_override")
def _no_admission_override(ctx: Context) -> str | None:
    return "an admission_override is recorded" if ctx.record.get("admission_override") else None


@_record("exact candidate head", "exact_candidate_head")
def _exact_candidate_head(ctx: Context) -> str | None:
    head = _command_arg(ctx, "head")
    candidate = (ctx.record.get("handoff_request") or {}).get("head")
    recorded = (ctx.record.get("fork") or {}).get("head_sha")
    if not candidate or candidate != recorded:
        return "no candidate head is recorded for the current fork head"
    return None if head == candidate else "head is not the candidate head"


@_record("exact clean head", "exact_clean_head")
def _exact_clean_head(ctx: Context) -> str | None:
    head = _command_arg(ctx, "head")
    clean = ctx.record.get("clean_head_sha")
    if not clean:
        return "no clean head of riscv64 is recorded"
    return None if head == clean else "head is not the clean head"


@_record("write admission", "write_admission")
def _write_admission(ctx: Context) -> str | None:
    return lc.write_admission(ctx.record)


@_record("the upstream PR head is the controlled fork ref", "upstream_pr_on_controlled_ref")
def _upstream_pr_on_controlled_ref(ctx: Context) -> str | None:
    pr, fork = ctx.record.get("upstream_pr") or {}, ctx.record.get("fork") or {}
    if pr and pr.get("head_ref") == branches.UPSTREAM_REF and fork.get("repository_id") is not None \
            and pr.get("head_repository_id") == fork.get("repository_id"):
        return None
    return "the upstream PR head is not the controlled fork ref"


@_record(lc.REVIEW_HOLDINGS, "review_holdings")
def _review_holdings(ctx: Context) -> str | None:
    problems = [why for name in ("bound", "plan", "fork")
                if (why := lc.INVARIANTS[name].check(ctx.record))]
    return "; ".join(problems) or None


@_record("no open upstream PR", "no_open_upstream_pr")
def _no_open_upstream_pr(ctx: Context) -> str | None:
    # A PR whose head is not the upstream branch of the fork was tracked for
    # accounting only: the pipeline does not write it, so it holds back no
    # restart.
    if ctx.record.get("upstream_pr") is None or _upstream_pr_on_controlled_ref(ctx) \
            or _asserted(ctx, "upstream_pr_not_open"):
        return None
    return "an upstream PR is recorded and not observed closed"


def _pending_guard(guard: str, negated: bool, kinds: tuple[str, ...]) -> None:
    def check(ctx: Context) -> str | None:
        kind = (ctx.record.get("pending_human_action") or {}).get("kind")
        if (kind in kinds) != negated:
            return None
        return f"pending_human_action is {kind}"
    name = "pending_" + ("not_" if negated else "") + "_or_".join(kinds)
    _register(guard, name, "record", check)


for _guard, (_negated, _kinds) in lc.PENDING_GUARDS.items():
    _pending_guard(_guard, _negated, _kinds)


# Budgets. A budget remains while its count is below its limit.

def budget_count(name: str, ctx: Context) -> int | None:
    """The count of a budget, or ``None`` for a name that is no budget and
    that the caller did not supply in ``counts``."""
    if name in ctx.counts:
        return ctx.counts[name]
    record = ctx.record
    budget = record.get("budget") or {}
    if name == "task_total":
        return int(budget.get("attempts_used", 0))
    if name == "failed_tasks":
        return int(budget.get("failed_tasks", 0))
    if name == "test_reruns":
        return int(head_reruns(record)["count"])
    if name == "github_failures":
        return int(github_failures(record)["count"])
    return None


def fresh_reruns(record: dict) -> dict:
    """The rerun count that starts again for the head the record names."""
    return lc.fresh_reruns((record.get("fork") or {}).get("head_sha"))


def head_reruns(record: dict) -> dict:
    """The rerun count of the current head. A count recorded for another
    head, or none at all, is a count of zero for this one."""
    reruns = (record.get("budget") or {}).get("reruns")
    fresh = fresh_reruns(record)
    if not reruns or reruns.get("head_sha") != fresh["head_sha"]:
        return fresh
    return dict(fresh, **reruns)


def github_failures(record: dict) -> dict:
    """The count of failed GitHub calls and reads of the record, with every
    field: an absent one reads as nothing counted."""
    counted = (record.get("budget") or {}).get("github_failures")
    fresh = lc.fresh_github_failures()
    return dict(fresh, **counted) if isinstance(counted, dict) else fresh


def count_github_failure(record: dict, now: str, *, read: bool = False,
                         repository: bool = False) -> dict:
    """``budget.github_failures`` of ``record`` with one more failure at
    ``now``: a failed call, or a failed read of the upstream (``read``),
    which could not read the repository itself (``repository``). The first
    failure of a run starts its clock; the time of the last one spaces the
    next counted read."""
    counted = github_failures(record)
    if not int(counted["count"]) or not counted["since"]:
        counted = dict(lc.fresh_github_failures(), count=int(counted["count"]), since=now)
    counted["count"] = int(counted["count"]) + 1
    counted["at"] = now
    if read:
        counted["reads"] = int(counted["reads"]) + 1
        if repository:
            counted["repository"] = int(counted["repository"]) + 1
    return counted


def only_reads_counted(record: dict) -> bool:
    """Whether every counted failure is a failed read of the upstream: then a
    tick that reads the upstream starts the counter again. A failed call of
    the step is not answered by a read."""
    counted = github_failures(record)
    return int(counted["count"]) > 0 and int(counted["reads"]) >= int(counted["count"])


# Budgets whose counter is a field of the contribution record: all of them.
RECORD_COUNTERS = tuple(lc.BUDGETS)


def remains(name: str, ctx: Context) -> bool | None:
    """Whether the budget remains. ``github_failures`` is read for what
    failed: for a failed read of the upstream (the caller asserts
    ``base_branch_unread``) it remains until the retry window passed
    (``source_reads_spent``), and for a failed call while the count is below
    the limit."""
    count = budget_count(name, ctx)
    if count is None:
        return None
    if name == "github_failures" and name not in ctx.counts \
            and _asserted(ctx, "base_branch_unread"):
        return not source_reads_spent(ctx.record, ctx.policy, ctx.now)
    return count < lc.budget_limit(name, ctx.policy)


def task_total_spent(record: dict, policy: dict) -> bool:
    """Whether ``task_total`` is exhausted for the record."""
    ctx = Context(record, state_key(record), policy, "")
    return remains("task_total", ctx) is False


def task_retry_left(ctx: Context) -> bool:
    """Whether ``failed_tasks`` remains once the failure of the requested
    task is counted: the failure that reaches the limit gets no fresh task."""
    return int(budget_count("failed_tasks", ctx) or 0) + 1 \
        < lc.budget_limit("failed_tasks", ctx.policy)


# Ticks do not come on time: a scheduled run is delayed or skipped, and most
# ticks come from issue, comment, and push events. The time since the first
# counted failure of a run (`budget.github_failures.since`) is cut into slots
# of `retries.source_unavailable_minutes` divided by
# `retries.github_failures`, and a failed read is counted when it
# falls in a later slot than the last counted failure: a burst of ticks counts
# once, a tick a little early or late still counts, and a regular tick
# counts at most once per slot whatever its jitter.


def source_read_slot_length(policy: dict) -> timedelta:
    """The length of a spacing slot: ``retries.source_unavailable_minutes``
    divided by the limit of ``github_failures``."""
    minutes = int(lc.policy_value(policy, lc.SOURCE_READS_MINUTES_KEY))
    return timedelta(minutes=minutes) / max(1, lc.budget_limit("github_failures", policy))


def _source_read_slot(since: str, at: str, policy: dict) -> int:
    elapsed = datetime.fromisoformat(at) - datetime.fromisoformat(since)
    return max(0, elapsed // source_read_slot_length(policy))


def source_read_counted(record: dict, policy: dict, now: str) -> bool:
    """Whether a failed read at ``now`` is counted: the first failure of a
    run, or one in a later spacing slot since
    ``budget.github_failures.since`` than the last counted failure
    (``budget.github_failures.at``). A read in the same slot writes nothing,
    so a burst of ticks adds no events."""
    counted = github_failures(record)
    since, last = counted["since"], counted["at"]
    if not int(counted["count"]) or not since or not last:
        return True
    return _source_read_slot(since, now, policy) > _source_read_slot(since, last, policy)


def source_reads_spent(record: dict, policy: dict, now: str) -> bool:
    """Whether a failed read at ``now`` exhausts ``github_failures``: at
    least ``retries.source_unavailable_minutes`` minutes passed since the
    first counted failure of the run (``budget.github_failures.since``), and
    the counted failures (``budget.github_failures.count``), this one
    included when it is counted (``source_read_counted``), reached
    ``retries.github_failures``. A read that meets both is not held back by
    the spacing, and a burst of ticks (issue, comment, and push events tick
    too) never exhausts it alone. A count recorded without its start time is
    not exhausted: the next charge records the start."""
    counted = github_failures(record)
    since, count = counted["since"], int(counted["count"])
    if not count or not since:
        return False
    minutes = int(lc.policy_value(policy, lc.SOURCE_READS_MINUTES_KEY))
    if datetime.fromisoformat(now) - datetime.fromisoformat(since) < timedelta(minutes=minutes):
        return False
    if source_read_counted(record, policy, now):
        count += 1
    return count >= lc.budget_limit("github_failures", policy)


def exhausted(record: dict, names: tuple[str, ...], *, policy: dict, now: str,
              ci_evidence: dict | None = None) -> list[str]:
    """The budgets among ``names`` whose count has reached its limit, in that
    order."""
    ctx = Context(record, state_key(record), policy, now, ci_evidence=ci_evidence)
    return [name for name in names if remains(name, ctx) is False]


def _remain(*names: str) -> Callable[[Context], str | None]:
    def check(ctx: Context) -> str | None:
        for name in names:
            left = remains(name, ctx)
            if left is None:
                return f"the count of {name} is not known"
            if not left:
                return f"{name} is exhausted"
        return None
    return check


def _any_exhausted(*names: str) -> Callable[[Context], str | None]:
    def check(ctx: Context) -> str | None:
        unknown = None
        for name in names:
            left = remains(name, ctx)
            if left is False:
                return None
            if left is None:
                unknown = name
        if unknown:
            return f"the count of {unknown} is not known"
        return f"{' and '.join(names)} remain"
    return check


for _name in lc.BUDGETS:
    _register(f"{_name} remains", f"{_name}_remains", "record", _remain(_name))
    _register(f"{_name} exhausted", f"{_name}_exhausted", "record", _any_exhausted(_name))


@_record(lc.TASK_RETRY_REMAINS, "task_retry_remains")
def _task_retry_remains(ctx: Context) -> str | None:
    if remains("task_total", ctx) is False:
        return "task_total is exhausted"
    if not task_retry_left(ctx):
        return "this failure spends failed_tasks"
    return None


@_record(lc.FAILED_TASKS_COUNTED, "failed_tasks_counted")
def _failed_tasks_counted(ctx: Context) -> str | None:
    return None if int(budget_count("failed_tasks", ctx) or 0) > 0 \
        else "failed_tasks counts no task"


# The pending action of `exhaust_github_failures` for a failed call, by the
# step of `handoff.preparing` whose effect the call makes.
CALL_FAILURES = {
    lc.STEP_UPSTREAM_BRANCH: "upstream_branch_failed",
    lc.STEP_PACKAGE: "submission_comment_failed",
}


def github_exhaustion(ctx: Context) -> tuple[str, str] | str:
    """The pending action and counter of ``exhaust_github_failures`` for what
    the caller established as failed, or why the row does not apply.

    * A failed read of the upstream (``base_branch_unread``): once the retry
      window passed (``source_reads_spent``), `upstream_unavailable` when
      the caller found most failed reads could not read the repository
      itself (``upstream_repository_unread``), else
      `base_branch_unavailable`.
    * A failed call, once the count reached the limit: of the provisioning
      pass (``provisioning_failed_temporarily``), of the development PR of a
      published head (``development_pr_due``; in `development.fix_needed`
      only while `task_total` remains, whose exhaustion comes first), or of
      the effect of the step of `handoff.preparing` (``CALL_FAILURES``)."""
    counter = "github_failures"
    if _asserted(ctx, "base_branch_unread"):
        if not source_reads_spent(ctx.record, ctx.policy, ctx.now):
            return "github_failures remains"
        if _asserted(ctx, "upstream_repository_unread"):
            return lc.UPSTREAM_UNAVAILABLE, counter
        return lc.BASE_BRANCH_UNAVAILABLE, counter
    if _asserted(ctx, "provisioning_failed_temporarily"):
        kind = lc.PROVISIONING_EXHAUSTED
    elif _asserted(ctx, "development_pr_due"):
        if ctx.state == "development.fix_needed" and remains("task_total", ctx) is False:
            return "task_total is exhausted first"
        kind = lc.DEVELOPMENT_PR_NOT_OPENED
    elif ctx.state == lc.SUBMISSION_PREPARING and lc.submission_step(ctx.record) in CALL_FAILURES:
        kind = CALL_FAILURES[lc.submission_step(ctx.record)]
    else:
        return "no failed call or read of the step is established"
    left = remains(counter, ctx)
    if left is None:
        return f"the count of {counter} is not known"
    if left:
        return f"{counter} remains"
    return kind, counter


@_record(lc.GITHUB_FAILURES_EXHAUSTED, "github_failures_exhausted_for_step")
def _github_failures_exhausted(ctx: Context) -> str | None:
    found = github_exhaustion(ctx)
    if isinstance(found, str):
        return found
    listed = _pending_kinds(ctx, "exhaust_github_failures")
    return None if found[0] in listed else f"{found[0]} is not a failure of {ctx.state}"


def _pending_kinds(ctx: Context, verb: str) -> tuple[str, ...]:
    """The pending actions the row ``verb`` of the state lists."""
    try:
        sets = lc.find_edge(ctx.state, verb).transition.effects.sets
    except KeyError:
        return ()
    return tuple(kind for entry in sets if entry.startswith("pending_human_action=")
                 for kind in entry.partition("=")[2].split("|"))


@_record(lc.UPSTREAM_READ_WAIT, "upstream_read_wait")
def _upstream_read_wait(ctx: Context) -> str | None:
    # Failed reads name the counter `github_failures` with a pending action of
    # the upstream (the guard beside this one).
    pending = ctx.record.get("pending_human_action") or {}
    if pending.get("kind") in lc.UPSTREAM_READ_KINDS and pending.get("counter") == "github_failures":
        return None
    return "the wait was not entered because reads kept failing"


def recovery_exhaustion(ctx: Context) -> tuple[str, str] | str:
    """The pending action and counter of ``exhaust_failed_tasks`` for the failure
    the caller asserts, or why the row does not apply: exactly one failure is
    asserted, the task it concerns is held, and one of
    the budgets that recover it is exhausted (``task_total`` is named before
    ``failed_tasks``, so the resume starts the budget of the generation).
    ``failed_tasks`` is exhausted when this failure, once counted, reaches
    its limit (``task_retry_left``)."""
    failures = [fact for fact in lc.RECOVERY_FAILURES if _asserted(ctx, fact)]
    if len(failures) != 1:
        return "the failure whose recovery is exhausted is not established"
    budgets, kind = lc.RECOVERY_FAILURES[failures[0]]
    if not ctx.record.get("active_task"):
        return "no task is requested"
    unknown = None
    for name in budgets:
        left = task_retry_left(ctx) if name == "failed_tasks" else remains(name, ctx)
        if left is False:
            return kind, name
        if left is None:
            unknown = name
    if unknown:
        return f"the count of {unknown} is not known"
    return f"{' and '.join(budgets)} remain"


@_record(lc.RECOVERY_EXHAUSTED, "recovery_exhausted")
def _recovery_exhausted(ctx: Context) -> str | None:
    found = recovery_exhaustion(ctx)
    return found if isinstance(found, str) else None


@_record(lc.NO_DEVELOPMENT_PR_DUE, "no_development_pr_due")
def _no_development_pr_due(ctx: Context) -> str | None:
    """No task is requested while a published head awaits its development
    PR: the caller asserts ``development_pr_due`` when it read one."""
    if _asserted(ctx, "development_pr_due"):
        return lc.DEVELOPMENT_PR_DUE
    return None


@_record(lc.NOT_PIPELINE_FAILURE, "not_pipeline_failure")
def _not_pipeline_failure(ctx: Context) -> str | None:
    if _asserted(ctx, "pipeline_failure"):
        return lc.PIPELINE_FAILURE
    return None


@_record(lc.PROVISIONING_NEEDS_INTERVENTION, "provisioning_needs_intervention")
def _provisioning_needs_intervention(ctx: Context) -> str | None:
    if _asserted(ctx, "provisioning_blocked"):
        return None
    return "provisioning is not blocked"


@_record(lc.DEVELOPMENT_PROPOSAL_REJECTED, "development_proposal_rejected")
def _development_proposal_rejected(ctx: Context) -> str | None:
    if _asserted(ctx, "proposal_rejected_or_blocked"):
        return None
    if _asserted(ctx, "failure_not_caused_by_patch") and (
            remains("test_reruns", ctx) is False or carried_feedback(ctx.record)):
        return None
    return "the proposal is not rejected and the worker is not blocked"


# Facts: guards only the caller can observe. The name is what the caller
# asserts in ``facts``.
for _guard, _name in (
    (lc.PIPELINE_CHANGED, "pipeline_changed_since_pause"),
    ("intake label removed", "intake_label_removed"),
    ("the tracking issue is deleted", "tracking_issue_deleted"),
    (lc.DEVELOPMENT_PR_READ_BACK, "development_pr_read_back"),
    (lc.FORK_READ_BACK, "fork_and_ref_read_back"),
    (lc.PROVISIONING_FAILED_TEMPORARILY, "provisioning_failed_temporarily"),
    ("the prerequisite is corrected", "prerequisite_corrected"),
    (lc.TASK_WITHOUT_RESULT, "task_terminal_without_result"),
    (lc.PIPELINE_FAILURE, "pipeline_failure"),
    (lc.PIPELINE_FAILURE_CLEARED, "pipeline_failure_cleared"),
    (lc.PLAN_REJECTED, "plan_rejected"),
    (lc._ADMISSION, "development_admitted"),
    (lc.PATCH_SCOPE_COMPLETE, "patch_scope_complete"),
    ("verified plan decision park", "plan_decision_park"),
    ("verified plan decision close", "plan_decision_close"),
    (lc.CLOSE_CONFIRMED, "close_confirmed_by_pypi"),
    (lc.PATCH_PUSHED, "patch_pushed"),
    (lc.PATCH_PUSHED_REJECTED, "pushed_patch_rejected"),
    ("the proposal no longer applies to the fork head", "proposal_stale"),
    ("the worker reports a failure not caused by the patch", "failure_not_caused_by_patch"),
    (lc.HEAD_FAILED, "ci_failed_on_head"),
    (lc.HEAD_NOT_FAILED, "head_not_failed"),
    (lc._INTERRUPTED, "ci_interrupted_on_head"),
    (lc.HEAD_CANCELLED, "ci_cancelled_on_head"),
    (lc.HEAD_NOT_CANCELLED, "head_not_cancelled"),
    (lc.HEAD_CI_MISSING, "head_ci_missing"),
    ("authorized actionable review feedback", "actionable_review"),
    ("authorized explanation-only inquiry", "explanation_inquiry"),
    (lc.FEEDBACK_ANSWERED, "feedback_answered"),
    ("the observed fork head differs from the recorded head", "fork_head_changed"),
    ("the observed development PR does not match the recorded fork, ref, or PR, or is closed",
     "development_pr_mismatch"),
    ("every required CI job executed and passed on the exact head", "ci_passed_on_head"),
    (lc.SERIES_REQUIREMENTS_MET, "series_requirements_met"),
    (lc.CANDIDATE_FAILED, "candidate_head_failed"),
    (lc.CANDIDATE_NOT_FAILED, "candidate_head_not_failed"),
    ("the observed fork head differs from the candidate head", "candidate_head_changed"),
    ("the lease write and ref readback match the reviewed series, signed",
     "clean_head_read_back"),
    (lc.SUBMISSION_NEEDS_REPAIR, "submission_needs_repair"),
    (("a pull request is open from the upstream branch (upstream or in the fork), the development branch is "
                 "missing, or the record's development branch is not `riscv64-dev`"), "upstream_branch_blocked"),
    (lc.REWRITE_PASSED, "submission_rewrite_passed"),
    (lc.REWRITE_FAILED, "submission_rewrite_failed"),
    (lc.REWRITE_EXPIRED, "submission_rewrite_expired"),
    (lc.CLEAN_HEAD_CI_PASSED, "ci_passed_on_clean_head"),
    (lc.CLEAN_HEAD_CI_MISSING, "clean_head_ci_missing"),
    ("the package comment is read back", "submission_package_read_back"),
    ("an observation that does not satisfy verify_upstream_pr", "unverified_upstream_observation"),
    (lc.UPSTREAM_PR_ON_BASE, "upstream_pr_on_base"),
    (lc.UPSTREAM_PR_FROM_BRANCH, "upstream_pr_from_branch"),
    ("a compatible human author", "upstream_pr_human_author"),
    ("an executed blocking failure on the upstream PR head", "upstream_ci_failed"),
    ("every required CI job executed and passed on the upstream PR head", "upstream_ci_passed"),
    ("not yet recorded for this head and CI run", "upstream_failure_not_recorded"),
    ("the upstream PR head changed and the pipeline did not publish the change",
     "upstream_head_changed_externally"),
    ("the upstream PR is closed without merge", "upstream_pr_closed_unmerged"),
    ("the upstream PR is merged", "upstream_pr_merged"),
    (lc.REVISION_PUSHED, "revision_pushed"),
    (lc.REVISION_PUSHED_REJECTED, "pushed_revision_rejected"),
    (lc.REVISION_BRANCH_MOVED, "revision_branch_moved"),
    ("the proposal is rejected for the current revision, or the worker reports it is blocked",
     "proposal_rejected_or_blocked"),
    ("the worker reports that no change is needed", "no_change_needed"),
    (lc.CLARIFICATION_NEEDED, "clarification_needed"),
    ("release evidence does not yet satisfy the acceptance contract", "release_incomplete"),
    ("release evidence needs operator action", "release_needs_operator"),
    ("verified release coverage satisfies the acceptance contract", "release_verified"),
    ("the Result does not match the current generation, revision, and a requested task",
     "result_mismatch"),
    ("the observed upstream repository identity differs from the recorded one",
     "upstream_identity_changed"),
    (lc.PROCESSING_ERROR, "processing_error"),
    (lc.BASE_BRANCH_UNREAD, "base_branch_unread"),
    (lc.BASE_BRANCH_GONE, "base_branch_missing"),
    (lc.BASE_RENAMED_IN_PR, "base_renamed_in_pr"),
    (lc.UPSTREAM_READ_AGAIN, "upstream_read_again"),
    (lc.UPSTREAM_BRANCH_FREE, "upstream_branch_free"),
    (lc.TRACKED_PULL_READ, "tracked_pull_read"),
    (lc.TRACKED_PULL_ON_FORK, "tracked_pull_on_fork"),
    (lc.TRACKED_PULL_ELSEWHERE, "tracked_pull_elsewhere"),
):
    _fact(_guard, _name)

# ``upstream_pr_open_or_merged`` is required only when the pending action is
# ``pr_closed_unmerged``; the guard text states the condition.
_register(lc.PR_OPEN_AGAIN, "upstream_pr_open_or_merged", "fact",
          lambda ctx: None
          if (ctx.record.get("pending_human_action") or {}).get("kind") != "pr_closed_unmerged"
          or _asserted(ctx, "upstream_pr_open_or_merged")
          else "the upstream PR is not observed open again or merged")

# Facts read by a record predicate in addition to the fact predicates above.
EXTRA_FACTS = frozenset({"upstream_pr_not_open", "provisioning_blocked",
                         "upstream_repository_unread", "series_requirements_unmet",
                         "development_pr_due"})
FACT_NAMES = frozenset(p.name for p in PREDICATES.values() if p.kind == "fact") | EXTRA_FACTS
# Facts that state the opposite of each other; a caller that asserts both has
# established neither.
CONTRADICTORY_FACTS = (("tracked_pull_on_fork", "tracked_pull_elsewhere"),
                       ("candidate_head_failed", "candidate_head_not_failed"),
                       ("ci_failed_on_head", "head_not_failed"),
                       ("submission_rewrite_passed", "submission_rewrite_failed"),
                       ("base_branch_unread", "base_branch_missing"),
                       ("upstream_repository_unread", "base_branch_missing"),
                       ("upstream_read_again", "base_branch_unread"),
                       ("series_requirements_met", "series_requirements_unmet"))


def table_guards() -> set[str]:
    """Every guard text of the lifecycle table and its flags."""
    guards = {g for e in lc.table_edges() for g in e.transition.guard}
    for flag in lc.FLAGS.values():
        for _verb, t in flag.transitions():
            guards.update(t.guard)
    return guards


# --------------------------------------------------------------------------
# Verbs

# Commands the mask of the ``paused`` flag still admits.
PAUSED_COMMANDS = lc.PAUSED_COMMANDS

# Verbs that pipeline code takes through ``try_apply_transition``, with the module
# that takes them. ``return_for_repair`` is taken by observation at the gate
# and of the tests of the clean head in ``handoff.preparing``, and there by
# the controller for a build of the upstream branch whose reviewed series
# does not rebuild or whose lease conflicts, and for a package attempt that
# finds the upstream branch off the clean head.
PIPELINE_VERBS: dict[str, str] = {
    # Entering and leaving the submission gate, by observation, and the
    # review comments observed at the gate; an explanation is recorded on
    # the upstream PR only.
    "nominate_for_handoff": "pipeline.observe_ci",
    "return_for_repair": "pipeline.observe_ci",
    "record_actionable_review": "pipeline.observe_ci",
    "record_explanation": "pipeline.observe_ci",
    "record_head_change": "pipeline.observe_ci",
    # Observation of the published development head: a CI failure, and a
    # development PR that does not match the record.
    "record_ci_failure": "pipeline.observe_ci",
    # A required job cancelled for a cause the repair worker handles.
    "record_ci_cancelled": "pipeline.observe_ci",
    "return_for_feedback": "pipeline.observe_ci",
    "record_pr_mismatch": "pipeline.observe_ci",
    # A required job that was cancelled or lost its runner (in development,
    # only one that lost its runner): a rerun within `test_reruns`, and the
    # wait once it is spent.
    "rerun_interrupted_ci": "pipeline.observe_ci",
    "exhaust_test_reruns": "pipeline.observe_ci",
    # CI on the exact head that is complete and establishes no verdict.
    "require_head_ci": "pipeline.observe_ci",
    # The Result of a patch task: pushed and accepted, pushed and rejected by
    # a check made after the push, rejected with nothing pushed, or no longer
    # applicable to the fork head.
    "record_pushed_patch": "pipeline.tick",
    "reject_pushed_patch": "pipeline.tick",
    "reject_patch_proposal": "pipeline.tick",
    "discard_stale_patch": "pipeline.tick",
    # A failure the repair worker reports not caused by the patch, once the
    # worker run reran the failed jobs on the exact head and read the new
    # attempt back (or found nothing to rerun).
    "request_ci_rerun": "pipeline.tick",
    # The worker answered every question its task carried, changed nothing,
    # and its run posted the answers on the development PR.
    "answer_feedback": "pipeline.tick",
    # The wait for a human once `failed_tasks` is spent: where a task is
    # due, and for a task whose run ended without a usable Result.
    "exhaust_failed_tasks": "pipeline.steps.decide",
    # A worker Result that matches no request of the record, in any state.
    "record_late_effect": "pipeline.tick",
    # Task allocation, by the table's rows, and the exhaustion of its budgets
    # where a task is due.
    "begin_provisioning": "pipeline.steps.decide",
    "dispatch_planning": "pipeline.steps.decide",
    "request_patch": "pipeline.steps.decide",
    "request_repair": "pipeline.steps.decide",
    "request_upstream_revision": "pipeline.steps.decide",
    "request_review_revision": "pipeline.steps.decide",
    "exhaust_task_total": "pipeline.steps.decide",
    # A task whose run ended without a usable Result (taken by
    # `controller.terminal_task` for the reconciler and for an allocation
    # that names a spent task), and a planning run Result without a
    # usable plan.
    "allocate_task_retry": "pipeline.steps.decide",
    # A fresh task for a task whose run failed before its agent for a
    # failure of the pipeline, once the pipeline code changed (or a human
    # launched the controller): nothing is charged.
    "reallocate_after_pipeline_failure": "pipeline.steps.decide",
    "reject_plan": "pipeline.tick",
    # The verified plan decides: development on a new fork or on the
    # recorded one, a park, or a close.
    "admit_development": "pipeline.tick",
    "park_planning": "pipeline.tick",
    "close_planning": "pipeline.tick",
    # The submission command, the stop and resume commands, and refresh, on a
    # record in a state of the table, and the controller's own stops.
    "submit_upstream": "pipeline.steps.decide",
    "retract_submission": "pipeline.steps.decide",
    "abandon": "pipeline.steps.decide",
    "pause": "pipeline.steps.decide",
    "resume_pause": "pipeline.steps.decide",
    "park_contribution": "pipeline.steps.decide",
    "refresh_planning": "pipeline.steps.decide",
    "restart_generation": "pipeline.steps.decide",
    "pause_on_identity_change": "pipeline.steps.decide",
    # The resumes of the human waits of the table.
    "resume_planning": "pipeline.steps.decide",
    "resume_provisioning": "pipeline.steps.decide",
    "resume_ci": "pipeline.steps.decide",
    "resume_development": "pipeline.steps.decide",
    "resume_handoff": "pipeline.steps.decide",
    "resume_upstream_review": "pipeline.steps.decide",
    "resume_upstream_revision": "pipeline.steps.decide",
    "resume_release_observation": "pipeline.steps.decide",
    # The upstream PR a human names for the accounting of the contribution
    # (`/upstreaming track`), and the resume of the wait once a tracked PR
    # that was closed is open again; its merge and its closure are the verbs
    # of upstream review.
    "track_upstream_pr": "pipeline.steps.decide",
    "track_fork_pr": "pipeline.steps.decide",
    "resume_tracking": "pipeline.steps.decide",
    # The reminder of a pending human step.
    "record_reminder": "pipeline.steps.decide",
    # The stop after an unexpected error while one contribution was processed.
    "pause_on_processing_error": "pipeline.tick",
    # The intake label removed from a request that has not started.
    "withdraw_request": "pipeline.steps.decide",
    "withdraw_deleted_issue": "pipeline.steps.decide",
    # The upstream base branch, read where a task or provisioning is due: a
    # failed read within `github_failures`, and the human wait once the
    # upstream answers that the branch is missing. The wait once
    # `github_failures` is spent, for failed reads and for the failed calls
    # of an effect the controller makes itself.
    "record_source_unavailable": "pipeline.steps.decide",
    "require_base_branch": "pipeline.steps.decide",
    "exhaust_github_failures": "pipeline.steps.decide",
    # A base branch the upstream renamed while the upstream PR is open: the
    # record follows the rename the verified PR shows.
    "follow_renamed_base": "pipeline.steps.decide",
    "resume_renamed_base": "pipeline.steps.decide",
    # The wait that failed reads caused ends once the upstream is read again.
    "resume_upstream_read": "pipeline.steps.decide",
    # The fork and the development branch, which the controller creates
    # itself before planning: the outcome of its pass, the retries within
    # `github_failures`, and the wait once the failure is definite.
    "provision_fork": "pipeline.steps.decide",
    "record_provisioning_failure": "pipeline.steps.decide",
    "require_provisioning_intervention": "pipeline.steps.decide",
    # The development PR of a published head, which the controller opens
    # itself (``effects``): the row taken on its read-back.
    "open_development_pr": "pipeline.steps.decide",
    # The submission rewrite task: its allocation and the exhaustion of
    # `task_total` where it is due, its Results, which the trusted checks
    # decide, and a rewrite whose artifact expired.
    "request_submission_rewrite": "pipeline.steps.decide",
    "accept_submission_rewrite": "pipeline.tick",
    "reject_submission_rewrite": "pipeline.tick",
    "expire_submission_rewrite": "pipeline.steps.decide",
    # The handoff effects the controller makes itself (``effects``): the
    # upstream branch and the submission package, each taken on its
    # read-back, and the wait once a human is needed.
    "confirm_clean_head": "pipeline.steps.decide",
    "require_branch_intervention": "pipeline.steps.decide",
    "confirm_submission_package": "pipeline.steps.decide",
    # CI on the clean head, and the locked wait for the upstream PR, by
    # observation.
    "accept_clean_head_ci": "pipeline.observe_ci",
    "require_clean_head_ci": "pipeline.observe_ci",
    "verify_upstream_pr": "pipeline.observe_ci",
    "record_audit_observation": "pipeline.observe_ci",
    # Upstream review, by observation of the upstream PR: a CI failure on its
    # head once per head and run, its merge, and its closure without merge
    # (its head change and review comments are the verbs above); the Result
    # of a revision task.
    "record_upstream_ci_failure": "pipeline.observe_ci",
    "record_upstream_ci_pass": "pipeline.observe_ci",
    "record_merge": "pipeline.observe_ci",
    "record_pr_closed_unmerged": "pipeline.observe_ci",
    "record_pushed_revision": "pipeline.tick",
    "reject_pushed_revision": "pipeline.tick",
    "replan_revision": "pipeline.tick",
    "require_reviewer_answer": "pipeline.tick",
    "require_clarification": "pipeline.tick",
    # The official release, by observation (`release.decide` decides the row).
    "record_release_incomplete": "pipeline.observe_ci",
    "require_release_intervention": "pipeline.observe_ci",
    "verify_release": "pipeline.observe_ci",
}

def table_commands() -> frozenset[str]:
    """The commands of the lifecycle table, by their grammar verb."""
    texts = {e.transition.command for e in lc.table_edges()}
    for flag in lc.FLAGS.values():
        texts.update(t.command for t in (*flag.set_by.values(), *flag.cleared_by.values()))
    return frozenset(text.split()[-1] for text in texts if text)


# Commands the controller applies through this engine to a record in a state
# of the table: every command of the table. In the handoff phase every
# command is the table's.
TABLE_COMMANDS = table_commands()


def takes_command(record: dict, verb: str) -> bool:
    """Whether the command ``verb`` on ``record`` is applied by this engine."""
    if record.get("phase") == "handoff":
        return True
    return verb in TABLE_COMMANDS and state_key(record) in lc.LIFECYCLE


def table_verbs() -> set[str]:
    verbs = {e.verb for e in lc.table_edges()}
    for flag in lc.FLAGS.values():
        verbs.update(flag.set_by)
        verbs.update(flag.cleared_by)
    return verbs


# Verbs of the table that no pipeline code takes.
UNWIRED_VERBS: frozenset[str] = frozenset(table_verbs() - set(PIPELINE_VERBS))

# Every verb of ``UNWIRED_VERBS``, with the entry of the known-gaps page that
# records the open decision it waits on. A test requires the two to be equal.
# No decision is open: every verb of the table is taken by the pipeline.
OPEN_DECISIONS: dict[str, str] = {}

# Commands the grammar and the engine accept but the controller holds: the
# controller checks such a command against the table, then refuses it with
# this reason and changes nothing. No command is held: every command of the
# table is applied as its row states.
HELD_COMMANDS: dict[str, str] = {}


def resolve(state: str, verb: str, *, command: bool = True) -> tuple[lc.Transition, str]:
    """The transition ``verb`` from ``state`` and the state it leads to.
    Without a command (``command=False``) a clear of a flag that has a
    variant under another trigger is that variant (``Flag.variants``)."""
    if state not in lc.LIFECYCLE:
        raise TransitionError(f"{state} is not a state of the lifecycle table")
    for flag in lc.FLAGS.values():
        if verb in flag.set_by:
            return flag.set_by[verb], flag.set_moves.get(state, state)
        if not command and verb in flag.variants:
            return flag.variants[verb], state
        if verb in flag.cleared_by:
            return flag.cleared_by[verb], state
    try:
        edge = lc.find_edge(state, verb)
    except KeyError:
        raise TransitionError(f"{verb} does not leave {state}") from None
    return edge.transition, edge.target


def _mask(ctx: Context, verb: str, t: lc.Transition, target: str) -> str | None:
    """What the ``paused`` flag forbids (``lifecycle.masked_while_paused``)."""
    if not ctx.record.get("paused") or not lc.masked_while_paused(verb, t, ctx.state, target):
        return None
    if t.trigger == lc.Trigger.RESULT:
        return "contribution is paused; the Result no longer matches"
    if t.trigger == lc.Trigger.OBSERVATION:
        return "contribution is paused; the observation is read again after the resume"
    return "contribution is paused"


@dataclass
class _Evaluation:
    """The preconditions of a row and, when they hold, the record after it."""

    result: Ok | Refused
    ctx: Context | None = None
    transition: lc.Transition | None = None
    record: dict[str, Any] | None = None
    charged: tuple[str, ...] = ()
    restarted: dict[str, Any] | None = None


_TABLE_VERBS: set[str] | None = None


def _check_facts(facts) -> None:
    unknown = set(facts) - FACT_NAMES
    if unknown:
        raise TransitionError(f"unknown facts: {', '.join(sorted(unknown))}")
    for pair in CONTRADICTORY_FACTS:
        if set(pair) <= set(facts):
            raise TransitionError(f"contradictory facts: {' and '.join(pair)}")


def invariant_problems(record: dict) -> list[tuple[str, str]]:
    """The invariants the state of ``record`` requires that it violates
    (``lifecycle.REQUIREMENTS``), with why: empty for a record of a state
    outside the table."""
    state = state_key(record)
    if state not in lc.LIFECYCLE:
        return []
    return lc.requirement_problems(state, record)


# The rows a record that violates a requirement of its state may still take:
# the stops (the flag, `park`, `abandon`, `refresh`, a resume, a resolution),
# the audit of a late Result, the withdrawal of a contribution whose tracking
# issue is deleted, and the row that heals the requirement.
def exempt_from_requirements(verb: str, t: lc.Transition, name: str) -> bool:
    """Whether ``verb`` is taken from a record that violates the invariant
    ``name`` of its state."""
    # A deleted tracking issue ends the contribution whatever its record holds.
    if verb in ("record_late_effect", "withdraw_deleted_issue") \
            or verb in lc.INVARIANTS[name].heal:
        return True
    if any(verb in flag.set_by or verb in flag.cleared_by for flag in lc.FLAGS.values()):
        return True
    return t.trigger == lc.Trigger.COMMAND and t.command in lc.PAUSED_COMMANDS


def _guards(record: dict, verb: str, *, policy: dict, now: str, command: Command | None,
            facts, counts, ci_evidence
            ) -> tuple[Refused | None, Context | None, lc.Transition | None, str | None]:
    """The guards of the row of ``verb``: the first refusal, or ``None`` and
    the context, transition and target."""
    global _TABLE_VERBS
    if _TABLE_VERBS is None:
        _TABLE_VERBS = table_verbs()
    if verb not in _TABLE_VERBS:
        raise TransitionError(f"{verb} is not a verb of the lifecycle table")
    _check_facts(facts)
    state = state_key(record)
    try:
        t, target = resolve(state, verb, command=command is not None)
    except TransitionError as error:
        if state not in lc.LIFECYCLE:
            raise
        return Refused(Refusal.NOT_APPLICABLE, verb, None, str(error)), None, None, None
    ctx = Context(record, state, policy, now, command, frozenset(facts), dict(counts or {}),
                  ci_evidence)
    masked = _mask(ctx, verb, t, target)
    if masked:
        return Refused(Refusal.PAUSED, verb, None, masked), ctx, t, target
    broken = [(name, why) for name, why in invariant_problems(record)
              if not exempt_from_requirements(verb, t, name)]
    if broken:
        name, why = broken[0]
        return (Refused(Refusal.SOURCE_INVALID, verb, None, f"{state} requires {name}: {why}"),
                ctx, t, target)
    if not t.guard:
        raise TransitionError(f"{state} --{verb}-->: the row states no guard")
    for guard in t.guard:
        predicate = PREDICATES.get(guard)
        if predicate is None:
            raise TransitionError(f"guard {guard!r} has no predicate")
        why = predicate.check(ctx)
        if why:
            return Refused(predicate.refusal, verb, guard, why), ctx, t, target
    return None, ctx, t, target


def _evaluate(record: dict, verb: str, *, policy: dict, now: str, command: Command | None = None,
              facts=(), values: dict[str, Any] | None = None,
              counts: dict[str, int] | None = None,
              ci_evidence: dict | None = None) -> _Evaluation:
    refused, ctx, t, target = _guards(record, verb, policy=policy, now=now, command=command,
                                      facts=facts, counts=counts,
                                      ci_evidence=ci_evidence)
    if refused is not None:
        return _Evaluation(refused)
    # The effects are simulated on a copy: a record the schema refuses is
    # a refusal, known before anything is applied.
    rec, charged, restarted = _apply_effects(ctx, verb, t, target, dict(values or {}))
    if rec != record:
        rec["updated_at"] = now
    try:
        schemas.validate("contribution", rec)
    except schemas.SchemaError as error:
        return _Evaluation(Refused(Refusal.TARGET_INVALID, verb, None, str(error)[:2000]))
    # The record after the row satisfies the requirements of its target. A
    # row that may leave a broken record (a stop, a heal) adds no breach of
    # its own: the ones it carries from the source are kept.
    carried = {name for name, _why in invariant_problems(record)}
    for name, why in lc.requirement_problems(target, rec):
        if name in carried and exempt_from_requirements(verb, t, name):
            continue
        return _Evaluation(Refused(Refusal.TARGET_INVALID, verb, None,
                                   f"{target} requires {name}: {why}"))
    bumped = rec["revision"] != record["revision"]
    if bumped != (t.effects.revision == "bump"):
        raise TransitionError(f"{verb}: the revision rule is violated")
    return _Evaluation(Ok(verb, target), ctx, t, rec, charged, restarted)


def preconditions(record: dict, verb: str, *, policy: dict, now: str,
                  command: Command | None = None, facts=(),
                  values: dict[str, Any] | None = None, counts: dict[str, int] | None = None,
                  ci_evidence: dict | None = None) -> Ok | Refused:
    """Whether ``verb`` can be taken now: ``Ok`` with the state it leads to,
    or ``Refused`` with its kind. Pure: the record is never changed. The
    effects are simulated on a copy, so a record the schema would refuse is
    found here (``TARGET_INVALID``). Only ``try_apply_transition``, the tests
    and ``lifecycle check`` call it; a caller that wants a row takes it with
    ``try_apply_transition``. Raises ``TransitionError`` only for a call
    the table does not allow: a verb that is not in the table, an unknown or
    contradictory fact, a value for a field the row does not set, or a
    missing value."""
    return _evaluate(record, verb, policy=policy, now=now, command=command, facts=facts,
                     values=values, counts=counts, ci_evidence=ci_evidence).result


# The call sites outside the engine that may ask, without taking it, whether
# a row would be admitted (``row_admitted``): the trusted CI rerun workflow,
# which cannot take the row the reconciler takes later, the fold of a
# patch Result, which chooses its row by it, and the observation of
# interrupted CI, which takes no row while no completed run can be rerun.
ROW_QUERY_SITES = frozenset({("ci_rerun", "preflight"), ("tick", "fold_patch_result"),
                             ("observe_ci", "_rerun_interrupted")})


def row_admitted(record: dict, verb: str, *, policy: dict, now: str, facts=(),
                 command: Command | None = None, counts: dict[str, int] | None = None,
                 ci_evidence: dict | None = None) -> Refused | None:
    """The read-only query of ``ROW_QUERY_SITES``: ``None`` when the guards
    of ``verb`` hold, else its refusal. It evaluates the guards only (the
    effects need the values the row would set)."""
    refused, *_rest = _guards(record, verb, policy=policy, now=now, command=command, facts=facts,
                              counts=counts, ci_evidence=ci_evidence)
    return refused


# --------------------------------------------------------------------------
# Effects

# Values of ``sets`` entries the engine derives itself.
def _derived(name: str, ctx: Context) -> tuple[bool, Any]:
    if name == "paused":
        return True, True
    if name == "clean_head_ci_since":
        # The bounded wait for CI on the clean head: it starts with the row
        # that records the clean head, and again with a rerun and with the
        # resume of the handoff wait, which records none without a clean head.
        if ctx is None:
            return True, None
        waits = ctx.state != "handoff.waiting_human" or ctx.record.get("clean_head_sha")
        return True, ctx.now if waits else None
    if name in ("paused_at", "pending_human_action.reminded_at"):
        return True, ctx.now
    if name == "previous_phase":
        return True, ctx.record["phase"]
    if name == "scope_grant":
        # A resume that grants nothing keeps the grant already recorded;
        # the controller gives the value of one that grants a scope
        # (``controller.scope_grant``).
        return True, copy.deepcopy(ctx.record.get("scope_grant")) if ctx is not None else None
    if name == "upstream.base_ref" and ctx is not None and ctx.command is not None \
            and ctx.command.verb == "refresh":
        # The target branch of a new generation: the command's `branch`, else
        # the one the request asked for at intake (`reset_generation`).
        branch = _command_arg(ctx, "branch")
        if not branch:
            return True, intake.requested_target_branch(ctx.record["tracking_issue"])
        try:
            return True, intake.canonical_branch(branch)
        except intake.IntakeError as error:
            raise CommandRefused(str(error)) from None
    return False, None


# ``sets`` entries the engine always derives; the caller gives no value.
ENGINE_VALUES = (lc.TASK_FEEDBACK, lc.RERUNS)
# ``sets`` entries whose value the caller may omit.
OPTIONAL_VALUES = frozenset({"admission_override", "paused_reason", "paused_at_commit",
                             lc.PENDING_COUNTER})
# ``sets`` entries filled from the command's reason when no value is given.
REASON_VALUES = frozenset({"parked_reason", "paused_reason"})
# The `parked_reason` of a park command that gives no reason: a parked
# contribution always records why it is parked.
PARK_WITHOUT_REASON = "parked by command, no reason given"

_EMPTY: dict[str, Any] = {
    "pending_feedback_evidence_ids": [], "scope_coverage_complete": False, "paused": False,
    lc.FAILED_TASKS: 0, lc.GITHUB_FAILURES: lc.fresh_github_failures(),
}


def _put(record: dict, name: str, value: Any) -> None:
    *parents, leaf = name.split(".")
    node = record
    for part in parents:
        if not isinstance(node.get(part), dict):
            raise TransitionError(f"cannot set {name}: {part} is not recorded")
        node[part] = dict(node[part])
        node = node[part]
    node[leaf] = value


def reset_generation(record: dict) -> dict:
    """A record with every mutable lifecycle field reset; identity, events,
    evidence, and replay fences are kept. The `paused` flag and its fields
    are kept too: only the rows of the flag clear it, so a restart accepted
    while paused leaves the new generation paused until a resume. The
    upstream identity and base are cleared, except the target branch the
    request asked for at intake: the new generation is bound to that branch
    again, and to the upstream default branch only when none was asked for."""
    rec = copy.deepcopy(record)
    rec.update({
        "generation": int(record.get("generation", 0)) + 1, "refresh": None,
        "parked_reason": None, "terminal_reason": None,
        "previous_phase": None,
        "owners": {"primary": None, "backup": None, "submitter": None,
                   "handoff_reviewer": None},
        "admission_class": None, "admission_override": None, "scope_grant": None,
        "upstream": {"repository_id": None, "full_name": record["upstream"]["full_name"],
                     "base_ref": intake.requested_target_branch(record["tracking_issue"]),
                     "base_sha": None},
        "fork": None, "upstream_pr": None, "target_contract_id": None,
        "prerequisite_ids": [],
        # processed_results is kept as a replay fence against old run artifacts.
        "processed_review_ids": [], "processed_review_comment_ids": [],
        "processed_pr_conversation_comment_ids": [],
        "pending_feedback_evidence_ids": [], "active_task": None,
        "plan_evidence_id": None, "scope_coverage_complete": False,
        "scope_paths": None, "debug_commits": [], "clean_head_sha": None,
        "clean_head_ci_since": None, "clean_head_ci_dispatch": None,
        "clean_head_ci_evidence_id": None,
        "ci_rerun": None, "ci_bootstrap_head": None, "workflows_to_disable": None,
        "submission_rewrite_id": None,
        "handoff_request": None, "handoff_approval": None,
        "last_ci_evidence_id": None, "merge": None, "retirement": None,
        "release_acceptance": None, "pending_human_action": None,
    })
    rec["budget"] = lc.fresh_budget(record["budget"]["policy_id"])
    return rec


def _restart_counter(rec: dict, name: str) -> None:
    budget = rec["budget"] = dict(rec["budget"])
    if name == "task_total":
        budget["attempts_used"] = 0
    elif name == "failed_tasks":
        budget["failed_tasks"] = 0
    elif name == "test_reruns":
        budget["reruns"] = fresh_reruns(rec)
    elif name == "github_failures":
        budget["github_failures"] = lc.fresh_github_failures()


def _charge(rec: dict, name: str, ctx: Context) -> bool:
    """Charge a budget whose counter is in the record. Returns ``False`` for
    a counter that lives elsewhere."""
    budget = rec["budget"] = dict(rec["budget"])
    if name == "task_total":
        budget["attempts_used"] = int(budget.get("attempts_used", 0)) + 1
    elif name == "failed_tasks":
        budget["failed_tasks"] = int(budget.get("failed_tasks", 0)) + 1
    elif name == "github_failures":
        # A failed read of the upstream is counted as one, and the reads that
        # could not read the repository itself apart, so that the exhaustion
        # names the cause of most of the run.
        budget["github_failures"] = count_github_failure(
            rec, ctx.now, read=_asserted(ctx, "base_branch_unread"),
            repository=_asserted(ctx, "upstream_repository_unread"))
    elif name == "test_reruns":
        # Counted for the current head: the count of another head starts again.
        reruns = head_reruns(rec)
        budget["reruns"] = dict(reruns, count=int(reruns["count"]) + 1)
    else:
        return False
    return True


def _clear(rec: dict, before: dict, name: str) -> None:
    """Clear a field, or the part of it a qualified clear names."""
    if name == lc.CARRIED_FEEDBACK:
        carried = set(carried_feedback(before))
        rec["pending_feedback_evidence_ids"] = [
            i for i in before.get("pending_feedback_evidence_ids") or [] if i not in carried]
    elif name in lc.QUALIFIED_CLEARS:
        raise TransitionError(f"the qualified clear {name!r} is not implemented")
    else:
        _put(rec, name, copy.deepcopy(_EMPTY.get(name)))


def _apply_effects(ctx: Context, verb: str, t: lc.Transition, target: str,
                   values: dict[str, Any]) -> tuple[dict, tuple[str, ...], dict | None]:
    e = t.effects
    before = ctx.record
    declared = {lc._field_name(s) for s in e.sets} - set(ENGINE_VALUES)
    if e.task in ("allocate", "reallocate"):
        declared.add("active_task")
    extra = set(values) - declared
    if extra:
        raise TransitionError(
            f"{verb} does not set {', '.join(sorted(extra))}; the table row sets "
            f"{', '.join(sorted(declared)) or 'nothing'}")

    restarted = None
    named = (before.get("pending_human_action") or {}).get("counter")
    if e.restarts and named in e.restarts:
        count = budget_count(named, ctx)
        restarted = {"counter": named, "count": count}

    rec = reset_generation(before) if e.generation == "bump" else copy.deepcopy(before)
    if e.revision == "bump":
        rec["revision"] = before["revision"] + 1
    if restarted:
        _restart_counter(rec, restarted["counter"])

    carried = carried_feedback(before)
    for name in e.clears:
        _clear(rec, before, name)
    if e.task == "clear":
        rec["active_task"] = None
    elif e.task in ("allocate", "reallocate"):
        if not isinstance(values.get("active_task"), dict):
            raise TransitionError(f"{verb} allocates a task; active_task is required")
        rec["active_task"] = copy.deepcopy(values["active_task"])
        # A task carries the feedback the row records for it (``TASK_FEEDBACK``)
        # and none otherwise; a fresh task for the same task carries the
        # same feedback.
        rec["active_task"]["feedback_evidence_ids"] = carried if e.task == "reallocate" else []

    pending_kind = None
    counter: Any = None
    counter_declared = False
    exhaustion = None
    if lc.RECOVERY_EXHAUSTED in t.guard:
        exhaustion = recovery_exhaustion(ctx)
    elif lc.GITHUB_FAILURES_EXHAUSTED in t.guard:
        exhaustion = github_exhaustion(ctx)
    for entry in e.sets:
        name, literal, value = entry.partition("=")
        if name == "pending_human_action":
            if literal and "|" in value:
                # One of the listed kinds, derived from the failure.
                if not isinstance(exhaustion, tuple) or exhaustion[0] not in value.split("|"):
                    raise TransitionError(f"{verb}: the pending action of the failure is not "
                                          f"one of {value}")
                pending_kind = exhaustion[0]
            else:
                pending_kind = value if literal else values.get(name)
            if not isinstance(pending_kind, str) or not pending_kind:
                raise TransitionError(f"{verb} sets pending_human_action; its kind is required")
            continue
        if name == lc.PENDING_COUNTER:
            counter_declared = True
            if not literal and isinstance(exhaustion, tuple):
                counter = exhaustion[1]
            else:
                counter = value if literal else values.get(name)
            continue
        if name in lc.QUALIFIED_SETS and not rec.get(name.split(".")[0]):
            # A qualified set applies only where its condition holds: the
            # part of a field that is not recorded is not set.
            continue
        if literal:
            _put(rec, name, value)
            continue
        if name == lc.TASK_FEEDBACK:
            _put(rec, name, list(before.get("pending_feedback_evidence_ids") or []))
            continue
        if name == lc.RERUNS:
            continue  # derived below, from the head the row records
        derived, derived_value = _derived(name, ctx)
        if name in REASON_VALUES and verb in lc.CALLER_REASONS \
                and not (isinstance(values.get(name), str) and values[name].strip()):
            raise TransitionError(f"{verb} sets {name}; the caller states the reason")
        if name in values:
            _put(rec, name, copy.deepcopy(values[name]))
        elif derived:
            _put(rec, name, derived_value)
        elif name in REASON_VALUES and _command_arg(ctx, "reason"):
            _put(rec, name, _command_arg(ctx, "reason")[:2000])
        elif name == "parked_reason" and ctx.command is not None:
            _put(rec, name, PARK_WITHOUT_REASON)
        elif name in OPTIONAL_VALUES and (verb not in lc.CALLER_REASONS
                                          or name not in REASON_VALUES):
            _put(rec, name, None)
        else:
            raise TransitionError(f"{verb} sets {name}; a value is required")
    if pending_kind is not None:
        if counter is not None:
            allowed = lc.counters_named(lc.Edge(ctx.state, verb, target, t))
            if counter not in allowed:
                raise TransitionError(f"{verb} cannot name the counter {counter!r}")
        rec["pending_human_action"] = {"kind": pending_kind, "requested_at": ctx.now,
                                       "reminded_at": None, "escalated_at": None,
                                       "counter": counter}
    elif counter_declared:
        raise TransitionError(f"{verb} names a counter without a pending human action")
    if lc.RERUNS in e.sets:
        rec["budget"] = dict(rec["budget"], reruns=fresh_reruns(rec))

    charged_elsewhere = tuple(name for name in t.charges if not _charge(rec, name, ctx))
    if e.task == "reallocate" and "failed_tasks" in t.charges:
        # The fresh task of a failed one is its next attempt.
        attempt = int((before.get("active_task") or {}).get("attempt", 1))
        rec["active_task"] = dict(rec["active_task"], attempt=attempt + 1)
    rec["phase"], rec["activity"] = target.split(".", 1)
    return rec, charged_elsewhere, restarted


_CAUSE = {lc.Trigger.COMMAND: "command", lc.Trigger.OBSERVATION: "observation",
          lc.Trigger.RESULT: "result",
          lc.Trigger.TICK: "tick"}


def _apply_transition(evaluation: _Evaluation, record: dict, *, now: str,
                      cause_id: str | None, actor: dict | None,
                      details: dict[str, Any] | None) -> Applied:
    """Apply a row whose preconditions hold: the record after it and its
    event. Private: ``try_apply_transition`` is the one way to take a row."""
    ctx, t, rec = evaluation.ctx, evaluation.transition, evaluation.record
    verb, target = evaluation.result.verb, evaluation.result.target
    bumped = rec["revision"] != record["revision"]
    event = lc._event(record, rec, verb, _CAUSE[t.trigger], cause_id, now, bumped)
    info: dict[str, Any] = {"verb": verb, "from_state": ctx.state, "to_state": target}
    if t.charges:
        info["charged"] = list(t.charges)
    if evaluation.restarted:
        info["restarted"] = evaluation.restarted
    if lc.GITHUB_FAILURES_EXHAUSTED in t.guard:
        # What kept failing, which one verb records for every step.
        info["pending_human_action"] = rec["pending_human_action"]["kind"]
    if actor:
        info["actor"] = {"id": actor["id"], "login": actor["login"]}
    info.update(details or {})
    event["details"] = info
    return Applied(rec, event, verb, evaluation.charged, evaluation.restarted)


def try_apply_transition(record: dict, verb: str, *, policy: dict, now: str,
                         cause_id: str | None = None, command: Command | None = None,
                         facts=(), values: dict[str, Any] | None = None,
                         counts: dict[str, int] | None = None,
                         ci_evidence: dict | None = None, actor: dict | None = None,
                         details: dict[str, Any] | None = None) -> Applied | Refused:
    """Take the table transition ``verb`` from the state ``record`` is in when
    its preconditions hold (``preconditions``), else return the refusal.

    ``facts`` names the observations the caller established; ``values`` gives
    the value of each field the row sets that the engine cannot derive;
    ``counts`` supplies the counts of budgets that live outside the record;
    ``ci_evidence`` is the evidence record ``last_ci_evidence_id`` names, from
    which the failing CI job of the head is decided. A refusal leaves the
    record unchanged and emits nothing; the caller handles its kind as
    ``HANDLING`` declares for the call site. A call the table does not
    allow (an unknown verb or fact, a value for a field the row does not
    set, a missing value) raises ``TransitionError``."""
    evaluation = _evaluate(record, verb, policy=policy, now=now, command=command, facts=facts,
                           values=values, counts=counts, ci_evidence=ci_evidence)
    if isinstance(evaluation.result, Refused):
        return evaluation.result
    return _apply_transition(evaluation, record, now=now, cause_id=cause_id, actor=actor,
                             details=details)


def try_apply_one_of(record: dict, verbs, *, policy: dict, now: str,
                     prepare: Callable[[str], dict[str, Any]] | None = None,
                     **kwargs: Any) -> Applied | Refusals:
    """Take the one row among ``verbs`` whose guards hold, or return a
    refusal for each. ``prepare(verb)`` gives the arguments that depend on
    the row taken (``values``, ``details``, ``cause_id``); the others are
    common. More than one admitted row is a table error
    (``TransitionError``)."""
    common = {k: v for k, v in kwargs.items()
              if k in ("command", "facts", "counts", "ci_evidence")}
    refused: list[Refused] = []
    admitted = []
    for verb in dict.fromkeys(verbs):
        why, *_rest = _guards(record, verb, policy=policy, now=now,
                              command=common.get("command"), facts=common.get("facts", ()),
                              counts=common.get("counts"),
                              ci_evidence=common.get("ci_evidence"))
        (refused if why else admitted).append(why or verb)
    if len(admitted) > 1:
        raise TransitionError(f"{state_key(record)}: {', '.join(admitted)} apply together")
    if not admitted:
        return Refusals(tuple(refused))
    verb = admitted[0]
    out = try_apply_transition(record, verb, policy=policy, now=now,
                               **(kwargs | (prepare(verb) if prepare else {})))
    return out if isinstance(out, Applied) else Refusals((out,))


# --------------------------------------------------------------------------
# Commands


def command_verbs(record: dict, command: Command) -> list[str]:
    """The verbs ``command`` may take from the state the record is in."""
    text = f"/upstreaming {command.verb}"
    state = state_key(record)
    if state not in lc.LIFECYCLE:
        raise TransitionError(f"{state} is not a state of the lifecycle table")
    flag_verbs = [verb for flag in lc.FLAGS.values()
                  for verb, t in (*flag.set_by.items(), *flag.cleared_by.items())
                  if t.command == text]
    rows = [e.verb for e in lc.state_edges(state) if e.transition.command == text]
    if record.get("paused") and text == lc.RESUME:
        # A resume clears the flag first (`resume_pause`); a second one
        # leaves the wait.
        rows = []
    return flag_verbs + rows


def command_states(verb: str) -> list[str]:
    """The states of the table whose rows take the command ``verb``."""
    text = f"/upstreaming {verb}"
    return sorted({e.source for e in lc.table_edges() if e.transition.command == text})


def not_applicable(verb: str, state: str) -> str:
    """The reply to a command no row of ``state`` takes: where it applies."""
    states = command_states(verb)
    where = f"; it applies in {', '.join(f'`{s}`' for s in states)}" if states else ""
    return f"`/upstreaming {verb}` does not apply in `{state}`{where}"


def try_apply_command(record: dict, command: Command, *, policy: dict, now: str,
                      prepare: Callable[[str], dict[str, Any]] | None = None,
                      **kwargs: Any) -> Applied | Refusals:
    """Take the one row an authenticated command takes now, as the table
    defines it (``try_apply_one_of`` over ``command_verbs``), or the
    refusals: ``NOT_APPLICABLE`` naming where the command applies when no
    row of the state takes it."""
    verbs = command_verbs(record, command)
    if not verbs:
        return Refusals((Refused(Refusal.NOT_APPLICABLE, None, None,
                                 not_applicable(command.verb, state_key(record))),))
    return try_apply_one_of(record, verbs, policy=policy, now=now, command=command,
                            prepare=prepare, **kwargs)


# --------------------------------------------------------------------------
# Record states


def state_problem(record: dict) -> str | None:
    """Why a record's state is not one the lifecycle admits, or ``None``.

    A record is in a state of the table; a state of kind ``human_wait``
    names its pending action, and a human wait of the handoff phase carries a
    pending action the table enters it with.
    """
    key = state_key(record)
    state = lc.LIFECYCLE.get(key)
    if state is None:
        return f"{key} is not a lifecycle state"
    if state.kind == "human_wait" and not (record.get("pending_human_action") or {}).get("kind"):
        # Every row into a human wait sets the pending action, and no row in
        # it clears the action without setting it (`lifecycle check`).
        return f"{key} is a human wait without a pending action"
    if record["phase"] == "handoff" and state.kind in ("gate", "locked", "human_wait"):
        # Every handoff wait is entered through the table, which names its
        # pending action.
        kind = (record.get("pending_human_action") or {}).get("kind")
        if kind not in lc.pending_kinds(key):
            return f"{key} is never entered with pending_human_action {kind}"
    return None


# The states of the table that wait for a human (kinds `human_wait`, `gate`,
# and `locked`).
HUMAN_WAITS = frozenset(key for key, spec in lc.LIFECYCLE.items()
                        if spec.kind in lc.REMINDER_KINDS)


def waits_for_human(record: dict) -> bool:
    """Whether ``record`` is in a wait of the table for a human: a state of
    kind ``gate``, ``locked``, or ``human_wait`` (which always names its
    ``pending_human_action``, see `state_problem`). Only the rows the table
    lists for the state leave it."""
    return state_key(record) in HUMAN_WAITS


def stopped(record: dict) -> bool:
    """Whether a record is stopped: paused, parked, or terminal."""
    return bool(record.get("paused") or record["phase"] in lc.TERMINAL | {"parked"})


def record_late_effect(record: dict, *, policy: dict, now: str, cause_id: str | None,
                       details: dict[str, Any]) -> dict:
    """The audit event of the table's ``record_late_effect`` for ``record``:
    the rule applies in every state, under the stop flag too, and never
    changes the record."""
    outcome = try_apply_transition(record, "record_late_effect", policy=policy, now=now,
                                   cause_id=cause_id, facts={"result_mismatch"}, details=details)
    match dispatch(outcome, ("engine", "record_late_effect")):
        case Applied() as applied if applied.record == record:
            return applied.event
        case Applied():
            raise TransitionError(f"record_late_effect in {state_key(record)}: the record changed")
        case Bug(refused):
            raise TransitionRefused(refused, ("engine", "record_late_effect"))


# The fields of the record the schema does not require: an absent one reads
# as unknown. `paused_at_commit` is the version of the pipeline code a
# controller stop after a processing error ran (the controller resumes the
# stop once that code changed). `ci_rerun`, `ci_bootstrap_head` and
# `clean_head_ci_dispatch` record what an effect of the controller did on a
# head: an absent one reads as nothing recorded. `clean_head_ci_evidence_id`
# is the CI evidence that passed on the clean head: an absent one reads as
# tests that have not passed. `scope_grant` is what a resume of the command
# authority granted the write tasks: an absent one reads as no grant.
# `workflows_to_disable` names the fork workflows that must not run and that
# GitHub had not registered yet: an absent one reads as none.
OPTIONAL_RECORD_FIELDS = ("paused_at_commit", "ci_rerun", "ci_bootstrap_head",
                          "clean_head_ci_dispatch", "clean_head_ci_evidence_id", "scope_grant",
                          "workflows_to_disable")


# --------------------------------------------------------------------------
# Writes beside a row
#
# A few fields are recorded beside the row that a tick takes, or without a
# row where the table has none (each listed on the engine page). Each such
# write is named here with the fields it may change, a dotted name admitting
# only that part of a field; it never changes the state, the flag, the
# revision, or the generation. The rows themselves end a held publication
# (every row that folds its Result).

BESIDE_ROW: dict[str, tuple[str, ...]] = {
    # The upstream identity and base, bound from trusted API data once.
    "upstream_identity_bound": ("upstream.repository_id", "upstream.base_ref",
                                "upstream.base_sha"),
    # GitHub answers for the recorded repository id under another name
    # (renamed or transferred): the record follows the name.
    "upstream_renamed": ("upstream.full_name",),
    # A tick that read the upstream starts `github_failures` again when it
    # counts failed reads only (``only_reads_counted``): it counts
    # consecutive failures.
    "upstream_read": ("budget.github_failures",),
    # A task held in a handoff state, or at a step of `handoff.preparing`,
    # that requests none is dropped.
    "handoff_task_dropped": ("active_task",),
    # An accepted pushed patch: its files join the admitted scope.
    "patch_pushed": ("scope_paths",),
    # A call of an effect the controller makes itself failed, or its
    # read-back did not match: no row is taken, and the pass is counted in
    # `github_failures`.
    "github_call_failed": ("budget.github_failures",),
    # The rerun of the interrupted jobs that `rerun_interrupted_ci` or
    # `request_ci_rerun` asked for: the attempt each run was read back at,
    # or the rerun cleared when it could not be requested or read back.
    "ci_rerun_recorded": ("ci_rerun",),
    # CI started on a recorded development PR whose head got no workflow
    # run, by closing and reopening the PR: once per head.
    "ci_bootstrap_recorded": ("ci_bootstrap_head",),
    # The fork workflows that must not run and that GitHub had not
    # registered when the fork was set up (`provision_fork` records them):
    # each is taken off the list once it is disabled.
    "workflows_to_disable_recorded": ("workflows_to_disable",),
    # The run of the requested task is launched, once its task file is
    # committed and a run slot is free: its launch time.
    "task_launched": ("active_task.launched_at",),
    # The automatic resume of a stop the controller set failed at this
    # version of the pipeline code: it is attempted once per version.
    "restop_attempted": ("paused_at_commit",),
}


def record_beside(record: dict, write: str, *, now: str, **fields: Any) -> dict:
    """A copy of ``record`` with ``fields`` set by the write ``write`` of
    ``BESIDE_ROW``. Raises ``TransitionError`` for a field, or a part of a
    field, that the write does not name."""
    allowed = BESIDE_ROW.get(write)
    if allowed is None:
        raise TransitionError(f"{write} is not a write beside a row")
    new = copy.deepcopy(record)
    for name, value in fields.items():
        whole = name in allowed
        parts = {a.split(".", 1)[1] for a in allowed if a.startswith(name + ".")}
        if not whole and not parts:
            raise TransitionError(f"{write} does not write {name}")
        if not whole:
            before, after = record.get(name) or {}, value or {}
            changed = {k for k in set(before) | set(after) if before.get(k) != after.get(k)}
            if not isinstance(value, dict) or changed - parts:
                raise TransitionError(f"{write} writes only {', '.join(sorted(parts))} of {name}")
        new[name] = copy.deepcopy(value)
    if any(new.get(k) != record.get(k) for k in STATE_FIELDS):
        raise TransitionError(f"{write} cannot change the state, flag, revision, or generation")
    if new != record:
        new["updated_at"] = now
    schemas.validate("contribution", new)
    return new


# --------------------------------------------------------------------------
# Handling of refusals
#
# Every call site outside the engine that takes a row declares here what it
# does with each kind of refusal, and acts on it in a ``match`` over
# ``dispatch``: ``Skip`` (the row is not taken now; the site reports why),
# ``Take`` (the site takes the named row of the same state instead),
# ``LateEffect`` (a Result that matches nothing: ``record_late_effect``),
# ``Reply`` (a command: the reply names the refusal) or ``Bug`` (the caller
# raises ``TransitionRefused``, a processing error of the contribution).
# ``tests/test_handling.py`` checks that every entry names all the kinds,
# that every ``Take`` names a row of the same state and, for a budget that
# is exhausted, its exhaustion row, and that every call site has its entry
# and matches every disposition its entry uses. A site is ``(module,
# function)``; an entry is keyed by the site and the verb (several verbs
# that ``try_apply_one_of`` takes together are joined by ``|``).


@dataclass(frozen=True)
class Skip:
    refused: Refused | Refusals


@dataclass(frozen=True)
class Take:
    verb: str
    refused: Refused | Refusals | None = None


@dataclass(frozen=True)
class LateEffect:
    refused: Refused | Refusals


@dataclass(frozen=True)
class Reply:
    refused: Refused | Refusals


@dataclass(frozen=True)
class Bug:
    refused: Refused | Refusals


Disposition = Skip | Take | LateEffect | Reply | Bug
# A declaration of ``HANDLING``: a disposition class, or ``Take`` of a verb.
SKIP, LATE, REPLY, BUG = Skip, LateEffect, Reply, Bug


def TAKE(verb: str) -> Take:  # noqa: N802 - a declaration, like the classes
    return Take(verb)


# The kind of a group of refusals (``Refusals``): the one they share, else
# the first of this order. The rows ``try_apply_one_of`` chooses among are
# exclusive by their guards, so all but the one that is due fail on the
# guard that tells them apart (``GUARD_UNMET``, ``FACT_MISSING``,
# ``NOT_APPLICABLE``); the refusal of the row that is due comes first.
GROUP_ORDER = (Refusal.PAUSED, Refusal.COMMAND_MISMATCH, Refusal.FENCED, Refusal.SOURCE_INVALID,
               Refusal.TARGET_INVALID, Refusal.BUDGET_EXHAUSTED, Refusal.FACT_MISSING,
               Refusal.GUARD_UNMET, Refusal.NOT_APPLICABLE)


def refusal_kind(refused: Refused | Refusals) -> Refusal:
    """The kind of a refusal, or of a group of refusals (``GROUP_ORDER``)."""
    if isinstance(refused, Refused):
        return refused.kind
    kinds = refused.kinds()
    return next(kind for kind in GROUP_ORDER if kind in kinds)


def _verb_key(refused: Refused | Refusals) -> str:
    if isinstance(refused, Refused):
        return refused.verb or ""
    return "|".join(r.verb or "" for r in refused.refused)


def dispatch(outcome: Applied | Refused | Refusals, site: tuple[str, str],
             verb: str | None = None) -> Applied | Disposition:
    """``outcome`` itself when it is ``Applied``, else the disposition that
    ``HANDLING`` declares for the site, the verb (``verb`` names a group of
    ``try_apply_one_of``, or a command's verbs) and the kind of refusal."""
    if isinstance(outcome, Applied):
        return outcome
    key = (site[0], site[1], verb or _verb_key(outcome))
    entry = HANDLING.get(key)
    if entry is None:
        raise TransitionError(f"no handling is declared for {key}")
    declared = entry[refusal_kind(outcome)]
    if isinstance(declared, Take):
        return Take(declared.verb, outcome)
    return declared(outcome)


def applied(outcome: Applied | Refused | Refusals, site: tuple[str, str],
            verb: str | None = None) -> Applied:
    """The applied row at a site whose every refusal is a ``Bug``
    (``tests/test_handling.py`` checks that only such sites call it)."""
    match dispatch(outcome, site, verb):
        case Applied() as done:
            return done
        case Bug(refused):
            raise TransitionRefused(refused, site)
        case other:
            raise TransitionError(f"{site}: {type(other).__name__} is not handled here")


# The declarations by the family of the trigger (the defaults of each site;
# a site states what differs).
_ALL_BUG = dict.fromkeys(Refusal, BUG)
D_TICK = {**_ALL_BUG, Refusal.PAUSED: SKIP, Refusal.FENCED: SKIP, Refusal.FACT_MISSING: SKIP,
          Refusal.GUARD_UNMET: SKIP}
D_OBS = {**_ALL_BUG, Refusal.NOT_APPLICABLE: SKIP, Refusal.PAUSED: SKIP, Refusal.FENCED: SKIP,
         Refusal.GUARD_UNMET: SKIP}
D_RESULT = {**_ALL_BUG, Refusal.NOT_APPLICABLE: LATE, Refusal.PAUSED: LATE,
            Refusal.COMMAND_MISMATCH: LATE}
D_COMMAND = dict.fromkeys(Refusal, REPLY)


def _handling(base: dict, **overrides) -> dict:
    entry = dict(base)
    for name, declared in overrides.items():
        entry[Refusal[name]] = declared
    return entry


HANDLING: dict[tuple[str, str, str], dict[Refusal, Any]] = {}


def handles(module: str, function: str, verbs, base: dict, **overrides) -> None:
    """Declare the handling of ``verbs`` (each, or a group joined by ``|``)
    at the site ``(module, function)``."""
    for verb in ([verbs] if isinstance(verbs, str) else verbs):
        key = (module, function, verb)
        if key in HANDLING:
            raise ValueError(f"handling of {key} is declared twice")
        HANDLING[key] = _handling(base, **overrides)


# The handling of every call site, by module. ``Bug`` is the default for a
# kind a site never expects (the observation or the fold established what
# the row needs).
_OBS_STRICT = _handling(D_OBS, GUARD_UNMET=BUG)

# engine
handles("engine", "record_late_effect", "record_late_effect", _ALL_BUG)

# observe_ci: observations. A row an observation does not take now is read
# again on the next tick (``Skip``).
handles("observe_ci", "_observe_clean_head_ci", "return_for_repair", _OBS_STRICT)
# The outcome of an effect of the controller that returns the submission to
# development: left for the next pass when the record changed in this tick.
handles("decide", "_take_effect_row", "return_for_repair", D_OBS,
        NOT_APPLICABLE=SKIP, GUARD_UNMET=SKIP, FACT_MISSING=SKIP)
handles("observe_ci", "_observe_clean_head_ci", ("require_clean_head_ci", "accept_clean_head_ci"),
        D_OBS)
handles("observe_ci", "_observe_upstream_pr", ("verify_upstream_pr", "record_audit_observation"),
        _OBS_STRICT)
handles("observe_ci", "_record_explanation", "record_explanation", _ALL_BUG)
handles("observe_ci", "_record_review", "record_actionable_review", D_OBS, FACT_MISSING=SKIP)
# A head that moved in `development.fix_needed` without a development PR is
# not recorded: the controller opens its PR from there first, and the
# observation reads it again.
handles("observe_ci", "_observe_development", "record_head_change", D_OBS)
handles("observe_ci", "_observe_development",
        ("record_pr_mismatch", "record_ci_failure", "record_ci_cancelled"), _OBS_STRICT)
handles("observe_ci", "_observe_development",
        ("return_for_feedback", "nominate_for_handoff", "require_head_ci"), D_OBS)
handles("observe_ci", "_rerun_interrupted", "rerun_interrupted_ci", D_OBS,
        BUDGET_EXHAUSTED=TAKE("exhaust_test_reruns"))
handles("observe_ci", "_rerun_interrupted", "exhaust_test_reruns", _ALL_BUG)
handles("observe_ci", "_observe_gate",
        ("record_head_change", "return_for_repair", "record_ci_cancelled"), _OBS_STRICT)
handles("observe_ci", "_record_merge", "record_merge", _OBS_STRICT)
handles("observe_ci", "_observe_upstream_review",
        ("record_pr_closed_unmerged", "record_head_change", "record_upstream_ci_failure"), _OBS_STRICT)
handles("observe_ci", "_observe_upstream_review", "record_upstream_ci_pass", D_OBS)
handles("observe_ci", "_observe_tracked_pr", "record_pr_closed_unmerged", _OBS_STRICT)
handles("observe_ci", "_observe_release", "record_release_incomplete", _ALL_BUG)
handles("observe_ci", "_observe_release", ("require_release_intervention", "verify_release"),
        _ALL_BUG, PAUSED=SKIP)

# reconcile: Results, receipts and the recovery of a task.
handles("tick", "_reject_plan", "reject_plan", D_RESULT)
handles("tick", "fold_plan",
        ("close_planning", "park_planning", "admit_development"), D_RESULT)
handles("tick", "fold_submission_rewrite",
        ("accept_submission_rewrite", "reject_submission_rewrite"), D_RESULT)
# The first pushed patch is folded once its development PR is open
# (`development.waiting_ci` requires it, and a rejected head goes to a repair
# with its PR recorded): a Result refused for want of the PR is deferred in
# `development.agent_running`, and a bug elsewhere.
handles("tick", "fold_patch_result", ("record_pushed_patch", "reject_pushed_patch"), D_RESULT,
        GUARD_UNMET=SKIP)
handles("tick", "fold_patch_result",
        ("reject_patch_proposal", "reject_pushed_revision",
         "discard_stale_patch", "replan_revision", "request_ci_rerun", "record_pushed_revision",
         "require_reviewer_answer", "require_clarification", "answer_feedback"), D_RESULT)
# The stop after a processing error is the last resort: a refusal (already
# paused or terminal) is reported, never raised.
handles("tick", "tick", "pause_on_processing_error", dict.fromkeys(Refusal, SKIP))
# The controller's resume of its own stop waits while the code is unchanged
# (`fact_missing`), a task is requested (`fenced`), or the stop is stale or
# not its own (`guard_unmet`).
handles("tick", "_resume_after_error", "resume_pause", D_TICK)
# A heal is not taken from a paused record (the first tick after the resume
# heals it), nor the stop from one that is already stopped or terminal.
handles("tick", "_heal_invariant", "record_pr_mismatch", D_OBS)
handles("tick", "_heal_invariant", "pause_on_processing_error", _ALL_BUG,
        PAUSED=SKIP, GUARD_UNMET=SKIP)
# controller: the tick, the commands, and the rows of its own effects.
handles("decide", "_bind_source", "pause_on_identity_change", D_OBS)
handles("decide", "_follow_renamed_base", ("follow_renamed_base", "resume_renamed_base"),
        D_OBS, FACT_MISSING=SKIP)
handles("decide", "_resume_upstream_read", "resume_upstream_read", D_TICK)
handles("decide", "_source_unavailable",
        ("record_source_unavailable", "require_base_branch", "exhaust_github_failures"), D_TICK)
handles("decide", "tick", "withdraw_request", D_OBS, FACT_MISSING=SKIP)
handles("decide", "tick", "withdraw_deleted_issue", D_OBS, FACT_MISSING=SKIP)
handles("decide", "tick", "record_reminder", D_TICK)
handles("decide", "tick",
        ("exhaust_task_total", "exhaust_task_total|exhaust_failed_tasks",
         "exhaust_failed_tasks"), D_TICK, BUDGET_EXHAUSTED=SKIP)
handles("decide", "_due_allocation",
        ("dispatch_planning", "request_repair|request_patch",
         "request_submission_rewrite",
         "request_upstream_revision|request_review_revision"), D_TICK, BUDGET_EXHAUSTED=SKIP)
# A paused request does not begin provisioning, and the outcome of a
# provisioning pass is not folded for one.
handles("decide", "tick", "begin_provisioning", D_TICK)
handles("decide", "_fold_provisioning", "provision_fork", D_TICK)
handles("decide", "_fold_provisioning", "record_provisioning_failure", D_TICK,
        BUDGET_EXHAUSTED=TAKE("exhaust_github_failures"))
handles("decide", "_fold_provisioning",
        ("require_provisioning_intervention", "exhaust_github_failures"), D_TICK)
handles("decide", "allocate",
        ("dispatch_planning", "request_repair", "request_patch",
         "request_submission_rewrite",
         "request_upstream_revision", "request_review_revision"), _ALL_BUG)
# A record that breaks its state is left to the heal of its tick (nothing is
# decided for its task).
handles("decide", "terminal_task", "allocate_task_retry", D_TICK,
        BUDGET_EXHAUSTED=TAKE("exhaust_failed_tasks"), SOURCE_INVALID=SKIP)
handles("decide", "terminal_task", "reallocate_after_pipeline_failure", D_TICK,
        SOURCE_INVALID=SKIP)
handles("decide", "terminal_task", "exhaust_failed_tasks", _ALL_BUG)
# The effects the controller makes itself: the row of a read-back, the row
# of what the effect read instead, and the wait once `github_failures` is
# exhausted or the rewrite expired. A row the table does not take now (the
# record changed in this tick) is left for the next pass, which reads again.
handles("decide", "_take_effect_row",
        ("open_development_pr", "confirm_clean_head", "confirm_submission_package",
         "require_branch_intervention", "expire_submission_rewrite",
         "exhaust_github_failures"),
        D_TICK, NOT_APPLICABLE=SKIP, GUARD_UNMET=SKIP, BUDGET_EXHAUSTED=SKIP)
handles("decide", "_apply_table_command", "command", D_COMMAND)


# --------------------------------------------------------------------------
# Coverage of the table by the pipeline: ``python -m pipeline.engine``.


def coverage() -> dict[str, Any]:
    """How much of the table the pipeline takes through the engine."""
    kinds = [p.kind for g, p in PREDICATES.items() if g in table_guards()]
    return {
        "table_rows": sum(1 for _ in lc.table_edges()),
        "table_verbs": len(table_verbs()),
        "pipeline_verbs": sorted(PIPELINE_VERBS),
        "unwired_verbs": sorted(UNWIRED_VERBS),
        "open_decisions": dict(sorted(OPEN_DECISIONS.items())),
        "fenced_fields": list(FENCED_FIELDS),
        "writes_beside_a_row": sorted(BESIDE_ROW),
        "guards": {"record": kinds.count("record"), "fact": kinds.count("fact")},
        "held_commands": sorted(HELD_COMMANDS),
    }


def main() -> int:
    import json

    report = coverage()
    print(json.dumps(report, indent=2))
    print(f"{len(report['pipeline_verbs'])} of {report['table_verbs']} verbs are taken by the "
          f"pipeline; {len(report['unwired_verbs'])} wait on an open decision "
          f"({', '.join(report['unwired_verbs']) or 'none'})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
