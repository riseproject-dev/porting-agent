# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Contribution lifecycle: the lifecycle table and the record it describes.

The lifecycle table at the end of this module (``LIFECYCLE``, ``RULES``,
``FLAGS`` and ``BUDGETS``) is the definition of the contribution
state machine. Documentation and tests are derived from it, and
``engine.try_apply_transition`` is the write path that applies it to a record.

Nothing here performs remote effects or changes a record's state. The trusted
state publisher persists the engine's outcome; remote writers call
``publication_check`` immediately before an effect.

Revision rule: ``revision`` increments only when requested work changes (head
or base, approved scope/contract, or a human decision affecting work). Polls,
heartbeats and routine CI observations never increment it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Callable, NamedTuple

from pipeline import branches, schemas
from pipeline.common import REPOSITORY_ROOT, SCOPE_PATHS_MAX

TERMINAL = frozenset({"released", "closed"})

# Phases in which automated contribution writes to the fork may happen.
WRITE_PHASES = frozenset({"development", "handoff", "upstream_review"})


class TransitionError(ValueError):
    pass


@dataclass
class Outcome:
    record: dict[str, Any]
    accepted: bool
    reason: str | None
    event: dict[str, Any] | None


def _event(before: dict, after: dict, kind: str, cause_type: str, cause_id: str | None,
           now: str, bumped: bool) -> dict:
    keys = ("phase", "activity", "paused", "revision", "generation", "parked_reason")
    return {
        "schema_version": 1,
        "contribution_id": after["contribution_id"],
        "sequence": 0,  # assigned by the state store
        "at": now,
        "kind": kind,
        "from": {k: before.get(k) for k in keys if before.get(k) != after.get(k)},
        "to": {k: after.get(k) for k in keys if before.get(k) != after.get(k)},
        "cause": {"type": cause_type, "id": cause_id},
        "revision_bumped": bumped,
    }


# --------------------------------------------------------------------------
# Publication guard


def work_ref(record: dict) -> str:
    """The fork branch an automated writer of the record's phase writes
    (``branches``): the development branch ``riscv64-dev`` before the
    submission, and ``riscv64``, the branch of the upstream pull request,
    from it on. In the handoff phase only ``handoff.preparing`` writes it,
    and only the controller: no task of the handoff phase pushes."""
    if record.get("phase") in ("handoff", "upstream_review"):
        return branches.UPSTREAM_REF
    return branches.DEV_REF


def recorded_head(record: dict) -> str | None:
    """The recorded head of the branch the record's phase works on
    (``work_ref``): in upstream review the head of the upstream PR from
    the upstream branch (``upstream_pr.head_sha``, which ``verify_upstream_pr``
    records and ``record_head_change`` there updates), elsewhere the head of
    the development branch (``fork.head_sha``)."""
    upstream = record.get("upstream_pr") or {}
    if record.get("phase") == "upstream_review" and upstream.get("head_sha"):
        return upstream["head_sha"]
    return (record.get("fork") or {}).get("head_sha")


def publication_check(record: dict, *, expected_revision: int, expected_head: str | None,
                      observed_head: str | None, ref: str, repository: str,
                      expected_generation: int, task_key: str) -> str | None:
    """Re-read immediately before a fork write. Returns None when the write
    may proceed, otherwise the reason it must not. An effect that already
    passed this check may still finish after a later pause (best-effort
    pause, plan section 2); it is reconciled as a normal effect.

    The Result must match the task identity: the generation and revision of
    the record, and the task id of the requested task (``task_key``)."""
    if record["phase"] not in WRITE_PHASES:
        return f"phase {record['phase']} does not permit fork writes"
    state_name = f"{record['phase']}.{record['activity']}"
    state = LIFECYCLE.get(state_name)
    if record["phase"] == "handoff" and not (state and state.writes):
        # Every handoff state is a table state; the table says which of them
        # an automated writer may write the fork in.
        return f"state {record['phase']}.{record['activity']} does not permit fork writes"
    if state_name == SUBMISSION_PREPARING and submission_step(record) != STEP_UPSTREAM_BRANCH:
        # The state writes the upstream branch in one step only: no fork
        # write is admitted while its task runs or once the clean head is
        # recorded.
        return (f"state {state_name} does not permit fork writes at the step "
                f"{submission_step(record)}")
    if record.get("paused"):
        return "paused"
    expected_ref = work_ref(record)
    if ref != expected_ref:
        return f"ref {ref!r} is not {expected_ref!r}"
    fork = record.get("fork") or {}
    if expected_ref == branches.DEV_REF and branches.problem(fork):
        return f"the recorded development branch is not {branches.DEV_REF!r}"
    if repository != fork.get("name"):
        return "repository is not the recorded contribution fork"
    if int(record.get("generation", 0)) != expected_generation:
        return "work generation changed"
    if record["revision"] != expected_revision:
        return "work revision changed"
    work = record.get("active_task")
    if work is not None and work.get("dedupe_key") != task_key:
        return "the requested task is another task"
    if work is None:
        return "no requested task"
    if observed_head != expected_head:
        return "fork head changed since the proposal was made"
    return None


def fresh_reruns(head_sha: str | None = None) -> dict:
    """The rerun count of a head on which no test was rerun."""
    return {"head_sha": head_sha, "count": 0}


def fresh_github_failures() -> dict:
    """The count of failed GitHub calls and reads once it starts again:
    `count` failures in a row, the first at `since` and the last at `at`, of
    which `reads` were failed reads of the upstream and `repository` of
    those could not read the repository itself."""
    return {"count": 0, "since": None, "at": None, "reads": 0, "repository": 0}


def fresh_budget(policy_id: str) -> dict:
    """The budget of a generation that has spent nothing."""
    return {"policy_id": policy_id, "attempts_used": 0, "failed_tasks": 0,
            "reruns": fresh_reruns(), "github_failures": fresh_github_failures(),
            "spent_estimate_usd_cents": 0}


def new_contribution(*, contribution_id: str, project_id: str, issue: dict, upstream: str,
                     distributions: list[str], base_ref: str | None, policy_id: str,
                     now: str, follows: str | None = None) -> dict:
    rec = {
        "schema_version": 1,
        "contribution_id": contribution_id,
        "project_id": project_id,
        "revision": 0,
        "generation": 0,
        "refresh": None,
        "phase": "queued",
        "activity": "idle",
        "paused": False,
        "paused_at": None,
        "paused_reason": None,
        "paused_by": None,
        "parked_reason": None,
        "terminal_reason": None,
        "previous_phase": None,
        "tracking_issue": dict(issue),
        "owners": {"primary": None, "backup": None, "submitter": None, "handoff_reviewer": None},
        "admission_class": None,
        "admission_override": None,
        "distributions": distributions,
        "upstream": {"repository_id": None, "full_name": upstream, "base_ref": base_ref,
                     "base_sha": None},
        "fork": None,
        "upstream_pr": None,
        "target_contract_id": None,
        "prerequisite_ids": [],
        "processed_results": [],
        "processed_review_ids": [],
        "processed_review_comment_ids": [],
        "processed_pr_conversation_comment_ids": [],
        "active_task": None,
        "plan_evidence_id": None,
        "pending_feedback_evidence_ids": [],
        "scope_coverage_complete": False,
        "scope_paths": None,
        "debug_commits": [],
        "clean_head_sha": None,
        "clean_head_ci_since": None,
        "clean_head_ci_dispatch": None,
        "clean_head_ci_evidence_id": None,
        "ci_rerun": None,
        "ci_bootstrap_head": None,
        "workflows_to_disable": None,
        "submission_rewrite_id": None,
        "handoff_request": None,
        "handoff_approval": None,
        "last_ci_evidence_id": None,
        "merge": None,
        "retirement": None,
        "release_acceptance": None,
        "budget": fresh_budget(policy_id),
        "pending_human_action": None,
        "follows": follows,
        "created_at": now,
        "updated_at": now,
    }
    schemas.validate("contribution", rec)
    return rec


def write_admission(record: dict) -> str | None:
    """Gate before any destination write-capable work is submitted."""
    if not record.get("admission_class"):
        return "admission class not approved"
    if not record.get("fork") or not record["fork"].get("repository_id"):
        return "fork not provisioned/verified"
    if record["upstream"].get("base_sha") is None:
        return "no immutable upstream base SHA in the plan"
    return None


# --------------------------------------------------------------------------
# Names of the committed history
#
# The records and evidence of the state are in the current shape
# and under the current names: a change of either ships with a one-shot
# migration that rewrites them (``migrate``), and nothing reads an earlier
# shape. Committed events are never rewritten: they keep the names they were
# written with, and this is the one place that reads them. A reader of the
# event history (the status page, the tracking-issue ledger) translates a
# name with `current_name`, `current_verb`, or `current_counter`. Each entry
# maps a name that is no longer written to the name that replaced it.

HISTORIC_NAMES: dict[str, str] = {
    # The wait for upstream CI and review was named `waiting_ci`, like the
    # CI wait of development, until 2026-12-16.
    "upstream_review.waiting_ci": "upstream_review.waiting_ci_or_review",
    # The planning phase and its plan were once named `investigation` and
    # `dossier`: the phase, its states, and the task.
    "investigation": "planning",
    "investigation.idle": "planning.idle",
    "investigation.agent_running": "planning.agent_running",
    "investigation.waiting_human": "planning.waiting_human",
    # The verbs of its rows.
    "begin_investigation": "begin_provisioning",
    "dispatch_investigation": "dispatch_planning",
    "reject_dossier": "reject_plan",
    "park_investigation": "park_planning",
    "close_investigation": "close_planning",
    "resume_investigation": "resume_planning",
    "refresh_investigation": "refresh_planning",
    # Its pending human action, the evidence kind, and the field that names
    # the verified plan.
    "investigation_failed": "planning_failed",
    "dossier": "plan",
    "dossier_evidence_id": "plan_evidence_id",
    # The unit the controller requests was once named `work`: the field of
    # the record that holds it, the pending human actions of its failure and
    # its exhaustion, and the verbs that allocate it again or end its budget.
    "active_work": "active_task",
    "allocate_work_retry": "allocate_task_retry",
    "exhaust_work_total": "exhaust_task_total",
    "work_failed": "task_failed",
    "work_budget_exhausted": "task_budget_exhausted",
    # Verbs merged into one row each (2026-11-24): committed events keep the
    # name they were written with.
    "resume_clean_head_ci": "resume_ci",
    "resume_development_pr": "resume_ci",
    "resume_renamed_upstream": "resume_upstream_read",
    "exhaust_dispatch_recovery": "exhaust_failed_tasks",
    "exhaust_work_recovery": "exhaust_failed_tasks",
    "exhaust_publish_recovery": "exhaust_failed_tasks",
    # The retry counters were merged into four (2026-12-03): one exhaustion
    # verb per counter replaced the ones of the earlier counters.
    "exhaust_recovery": "exhaust_failed_tasks",
    "exhaust_planning_recovery": "exhaust_failed_tasks",
    "exhaust_investigation_recovery": "exhaust_failed_tasks",
    "exhaust_repair_attempts": "exhaust_failed_tasks",
    "exhaust_interrupted_reruns": "exhaust_test_reruns",
    "exhaust_source_reads": "exhaust_github_failures",
    "require_upstream_access": "exhaust_github_failures",
    "exhaust_development_pr_launches": "exhaust_github_failures",
    "exhaust_upstream_branch_retries": "exhaust_github_failures",
    "exhaust_comment_retries": "exhaust_github_failures",
    # The publication of a worker's patch by a separate trusted job was
    # replaced by the push of the worker run (2026-12-01).
    "record_publish_success": "record_pushed_patch",
    "record_revision_publish_success": "record_pushed_revision",
    "return_for_series_requirements": "return_for_feedback",
    # The row requests a new patch task and plans nothing (2026-12-02).
    "replan_development": "discard_stale_patch",
    # The controller creates the fork and the development branch before
    # planning (2026-12-02): the row that leaves the request for planning
    # records the fork, and one row admits development on it. The rows of
    # the removed state `provisioning.idle` (`start_operation`,
    # `confirm_provisioning`) have no current name.
    "begin_planning": "begin_provisioning",
    "readmit_development": "admit_development",
    # The automatic part of a submission is one state (2026-12-03): the
    # states of its steps are `handoff.preparing`, and the resumes of the
    # handoff wait one row. The resume of its CI wait was named `resume_ci`,
    # which development still has: an event of it from the handoff wait is
    # read by its row (``HISTORIC_ROWS``).
    "handoff.review_due": "handoff.preparing",
    "handoff.agent_running": "handoff.preparing",
    "handoff.building_upstream_branch": "handoff.preparing",
    "handoff.waiting_ci": "handoff.preparing",
    "handoff.preparing_submission": "handoff.preparing",
    "resume_submission_review": "resume_handoff",
    "resume_upstream_branch": "resume_handoff",
    "resume_submission_preparation": "resume_handoff",
}

# The counters an event may name (`details.charged`, `details.exhausted`)
# from before the record counted its retries in four, and the one that
# replaced each.
HISTORIC_COUNTERS: dict[str, str] = {
    "work_total": "task_total",
    # The counters of tasks that failed, each for one kind of failure.
    "work_recovery": "failed_tasks", "task_recovery": "failed_tasks",
    "dispatch_recovery": "failed_tasks", "publish_recovery": "failed_tasks",
    "investigation_attempts": "failed_tasks", "planning_attempts": "failed_tasks",
    "no_progress": "failed_tasks", "repair_attempts_cluster": "failed_tasks",
    # The two counters of test reruns on one head.
    "flaky_reruns": "test_reruns", "interrupted_reruns": "test_reruns",
    # The counters of failed reads and calls, and of the launches and
    # attempts of the remote operations before them.
    "source_reads": "github_failures", "fork_provisioning": "github_failures",
    "github_calls": "github_failures", "operation_launch": "github_failures",
    "upstream_branch": "github_failures", "submission_comment": "github_failures",
}


# A verb a committed event may carry that still names a row elsewhere: the
# row that replaced it from the state the event left.
HISTORIC_ROWS: dict[tuple[str, str], str] = {
    ("handoff.waiting_human", "resume_ci"): "resume_handoff",
}


def current_verb(verb, source):
    """The current name of the verb of a committed event that left
    ``source`` (a current state name)."""
    verb = current_name(verb)
    return HISTORIC_ROWS.get((source, verb), verb)


def current_name(name):
    """The current name of a lifecycle name a committed event may carry: the
    name that replaced a historic one, else ``name`` itself."""
    return HISTORIC_NAMES.get(name, name) if isinstance(name, str) else name


def current_counter(name):
    """The counter of the record that replaced the one a committed event
    names (``HISTORIC_COUNTERS``), else ``name`` itself. A charge is named
    ``<counter>`` or ``<counter>:<detail>``; the detail is dropped."""
    if not isinstance(name, str):
        return name
    name = name.partition(":")[0]
    return HISTORIC_COUNTERS.get(name, name)


# --------------------------------------------------------------------------
# Lifecycle table
#
# This is the definition of the contribution state machine. ``LIFECYCLE``
# lists every state a contribution can be in, keyed ``phase.activity``, with
# its properties and, in order, the transitions that leave it. Each
# transition is keyed by its verb and the state it leads to, and records its
# trigger, guard, effects on the record and the retry budgets it charges.
# ``RULES`` are transitions that apply in many states; each is written once
# and expanded into ``LIFECYCLE`` when this module is imported, so the table
# holds every row. ``FLAGS`` are the orthogonal overrides (``paused``) that
# do not change phase or activity. ``BUDGETS`` names every retry budget: what
# one charge is, where the count lives, the ``policy.yaml`` key that sets its
# limit, and the exhaustion verbs that leave it.
#
# ``DIAGRAM_SECTIONS`` is presentation metadata used to render the table as
# diagrams; it selects and orders table entries but adds no transitions.
# ``check_table`` (``scripts/check-lifecycle.py``) verifies that the tables
# are consistent.


class Trigger(StrEnum):
    """What causes a transition to be taken."""

    COMMAND = "command"
    OBSERVATION = "observation"
    RESULT = "result"
    TICK = "tick"


TRIGGER_DESCRIPTIONS = {
    Trigger.COMMAND: "An authorized `/upstreaming` command. Commands that activate or approve work "
                     "name the exact current revision; stop commands may name a stale one.",
    Trigger.OBSERVATION: "A read-only observation by the collector: fork branch, CI runs, pull "
                         "requests, review comments, or releases.",
    Trigger.RESULT: "A verified Result of a planner or worker run folded by reconciliation. A Result is folded "
                    "only when it matches the current generation, revision, and a requested task; "
                    "any other Result takes `record_late_effect`. Each Result records its token "
                    "usage in the events.",
    Trigger.TICK: "A controller decision without new input: task allocation, a remote effect "
                  "the controller made and read back in its own pass, a budget charge or "
                  "exhaustion, a deadline, or the stop after an unexpected error while one "
                  "contribution was processed.",
}

KIND_DESCRIPTIONS = {
    "auto_wait": "Waits for an automatic trigger; the controller acts without a human. A guard "
                 "that does not hold yet (an upstream identity that is not bound yet) keeps "
                 "the contribution here; there is no separate wait for it.",
    "running": "A requested task is in progress, or the controller makes a remote effect in "
               "its own pass.",
    "human_wait": "A recorded `pending_human_action` names what a human must do; "
                  "`/upstreaming resume` continues.",
    "gate": "Waits for a human command that starts the next step.",
    "locked": "Write-fenced wait: only the listed exits leave it, and no task, patch, or branch write happens while here.",
    "generation_end": "The current generation has ended; the record is kept for audit and late-effect reconciliation until a clean restart with "
                      "`/upstreaming refresh`.",
    "terminal": "No transition leaves this state.",
}

# The identity of a requested task. A Result names all three; a Result that
# differs in any of them is never folded and never published.
TASK_IDENTITY = ("generation", "revision", "task id")


@dataclass(frozen=True)
class Effects:
    """Record effects of a transition.

    ``revision`` and ``generation`` are ``keep`` or ``bump``; a generation
    bump resets every mutable lifecycle field and keeps identity and replay
    fences. ``task`` is what happens to the requested task (``active_task``):
    ``keep``, ``clear``, ``allocate`` (a new task for this state) or
    ``reallocate`` (a fresh task, at the next revision, for the same task). ``sets`` and
    ``clears`` name record fields; ``field=value`` names the value set. A
    clear in ``QUALIFIED_CLEARS`` clears only the part of a field it names.
    ``restarts`` names the budgets whose counter the transition may start
    again: it starts exactly the one named in ``pending_human_action.counter``,
    and none when no counter is named.
    """

    revision: str = "keep"
    generation: str = "keep"
    task: str = "keep"
    sets: tuple[str, ...] = ()
    clears: tuple[str, ...] = ()
    restarts: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.revision not in ("keep", "bump") or self.generation not in ("keep", "bump"):
            raise ValueError("revision and generation are keep or bump")
        if self.task not in ("keep", "clear", "allocate", "reallocate"):
            raise ValueError(f"unknown task effect {self.task!r}")


@dataclass(frozen=True)
class Transition:
    """One transition, stored under the ``(verb, target)`` key of its state.

    ``command`` is the `/upstreaming` command that triggers it. ``guard``
    lists every condition that must hold; an unconditional transition states
    ``(ALWAYS,)``. ``charges`` names the ``BUDGETS`` entries one taking of
    this transition charges, and ``exhausts`` the ones whose exhaustion it
    is: an explicit declaration, so that the wording of a guard never
    decides it.
    """

    trigger: Trigger
    command: str | None = None
    guard: tuple[str, ...] = ()
    effects: Effects = field(default_factory=Effects)
    charges: tuple[str, ...] = ()
    description: str = ""
    exhausts: tuple[str, ...] = ()


@dataclass(frozen=True)
class State:
    """One state and the transitions that leave it.

    ``launches``: the controller may allocate a task or launch remote effects
    from this state (subject to the flags). ``writes``: automated writers may
    write the contribution fork while the contribution is in this state.
    ``transitions`` maps ``(verb, target)`` to the transition, in order;
    ``target`` is a state key, or ``SELF`` for a transition that keeps the
    state. A verb leads from a state to one target only, so the machine is
    deterministic; several verbs may lead to the same target.
    """

    kind: str
    launches: bool
    writes: bool
    description: str
    transitions: dict[tuple[str, str], Transition] = field(default_factory=dict)
    # The invariants (``INVARIANTS``) every record in the state satisfies.
    requires: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.kind not in KIND_DESCRIPTIONS:
            raise ValueError(f"unknown state kind {self.kind!r}")


@dataclass(frozen=True)
class Rule:
    """A transition that applies in many states, written once.

    The rule's verb leads to ``target`` (a state key, or ``SELF``) from every
    state whose kind is in ``kinds`` (every kind when empty) and whose key
    matches a pattern in ``states`` (every state when empty), except the
    states matching ``exclude`` that do not also match ``include``.
    ``applies`` says the same in words. ``expand_rules`` adds one row per
    matching state to ``LIFECYCLE``.
    """

    target: str
    transition: Transition
    applies: str
    kinds: tuple[str, ...] = ()
    states: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    include: tuple[str, ...] = ()


@dataclass(frozen=True)
class Flag:
    """An orthogonal override stored in ``field``.

    ``set_by`` and ``cleared_by`` map a verb to its transition; they apply
    from every non-terminal state and keep phase and activity. The one
    exception is ``set_moves``: setting the flag clears the requested task,
    so a state that holds a requested task is left for the state in which that
    task is due again. A setter that is not a command records its reason. ``mask`` says what each trigger may still do while
    the flag is set. ``variants`` maps a verb of ``cleared_by`` to the same
    clear under another trigger, with its own guards (the controller's
    resume after a processing error): the engine takes it when no command
    is given.
    """

    field: str
    description: str
    set_by: dict[str, Transition]
    cleared_by: dict[str, Transition]
    set_moves: dict[str, str]
    mask: dict[Trigger, str]
    variants: dict[str, Transition] = field(default_factory=dict)

    def transitions(self) -> list[tuple[str, Transition]]:
        """Every setter, clearer and variant of a clearer, as (verb,
        transition)."""
        return [*self.set_by.items(), *self.cleared_by.items(), *self.variants.items()]


@dataclass(frozen=True)
class Budget:
    """A retry budget.

    The limit is the value at ``policy_key`` in ``policy.yaml``. ``unit``
    is what one charge is, ``counter`` where the count lives and what starts
    it again. When the count reaches the limit, one of ``exhaustion_verbs``
    is taken instead of the charging verb, from the charging state or the
    state the charging verb leads to; its row declares the budget in
    ``Transition.exhausts``. ``infrastructure`` marks a budget spent on
    infrastructure failures: its exhaustion always leads to a human wait of
    the same phase and never ends the generation. Every exhaustion that
    leads to a human wait names its counter in
    ``pending_human_action.counter``, and the resume from that wait starts
    exactly that counter again.
    """

    policy_key: str
    unit: str
    counter: str
    exhaustion_verbs: tuple[str, ...]
    infrastructure: bool = False


SELF = "@self"
ALWAYS = "always"  # the guard of an unconditional transition
_C, _O, _R, _K = (Trigger.COMMAND, Trigger.OBSERVATION, Trigger.RESULT, Trigger.TICK)
_E = Effects

PARK = "/upstreaming park"
ABANDON = "/upstreaming abandon"
RESUME = "/upstreaming resume"
REFRESH = "/upstreaming refresh"
TRACK = "/upstreaming track"

INITIAL_STATE = "queued.idle"
INITIAL_VERB = "accept_request"

# Guard conditions that the consistency check reads.
EXACT_REVISION = "exact revision"
ANY_REVISION = "any revision, current or stale"
NOT_PAUSED = "not paused"
NO_TASK = "no requested task"
# A task names the verified upstream repository identity and base, bound from
# trusted API data (`upstream.repository_id`, `upstream.base_ref`,
# `upstream.base_sha`). Every row that allocates a task requires them; a
# restart clears them, and the tick that restarts binds them again.
UPSTREAM_BOUND = "upstream identity and base bound"
# The upstream repository and base branch, read by the collector in the
# states that need them (`BASE_BRANCH_WAITS`). A definitive answer about the
# branch (it does not exist, or GitHub redirects it to the branch it was
# renamed to) leads to the human wait at once; any other failed read is
# charged to `github_failures`, and its exhaustion leads to the same wait, with
# the pending action of the cause: the base branch, or the repository itself
# (deleted, made private, or no longer readable with the token). A
# repository GitHub answers for under another name (renamed or transferred)
# is read under that name, and the record follows it (`upstream_renamed`).
BASE_BRANCH_UNREAD = "the upstream repository or its base branch could not be read, and the upstream did not say that the branch is missing"
BASE_BRANCH_GONE = "the upstream says that the base branch does not exist or was renamed"
# The upstream PR the locked wait verifies targets the frozen base, or the
# name GitHub redirects it to after a rename, when that branch still
# contains the recorded base commit.
UPSTREAM_PR_ON_BASE = ("an open PR, or one merged since the package was posted, against the upstream repository and the frozen base, or the name the upstream renamed it to when that branch "
                       "contains the recorded base commit")
# The head of the PR a human opened from the package: the repository and the
# branch identify it, not the commit, which an update of the branch changes.
UPSTREAM_PR_FROM_BRANCH = "its head is the upstream branch of the contribution fork, at any commit"
# The automatic end of a wait that failed reads caused: reads succeed again.
UPSTREAM_READ_AGAIN = "the upstream repository and its base branch are read again"
# The automatic end of a wait that failed reads caused: the upstream is
# read again with its recorded id.
UPSTREAM_READ_WAIT = "the wait was entered because reads kept failing, not because the upstream said that the branch is missing"
BASE_BRANCH_UNAVAILABLE = "base_branch_unavailable"
# A failed read exhausts `github_failures` only once this many minutes have
# passed since the first counted failure and a small count of reads in
# distinct spacing slots failed: the controller ticks on issue, comment, and
# push events too, so a count of ticks alone can be spent in minutes, and a
# scheduled tick may come hours apart, so a large count alone would wait
# for days.
SOURCE_READS_MINUTES_KEY = "retries.source_unavailable_minutes"
UPSTREAM_UNAVAILABLE = "upstream_unavailable"
# The pending actions of a wait that failed reads of the upstream caused.
UPSTREAM_READ_KINDS = (BASE_BRANCH_UNAVAILABLE, UPSTREAM_UNAVAILABLE)
# The upstream renamed the base branch while the upstream PR is open: GitHub
# retargets the PR to the new name. The record follows the rename once the
# verified PR targets the new name and the history of the new name contains
# the recorded base commit.
BASE_RENAMED_IN_PR = ("the upstream renamed the base branch, the open upstream PR now targets the new name, and the new name's history contains the "
                      "recorded base commit")
# An upstream PR a human names with `/upstreaming track`, in upstream review
# or after a park, as the one the contribution follows: a PR the maintainers
# opened in place of the recorded one, a PR from another fork or branch, an
# upstream work in progress for which planning parked the request, or a new
# PR from the upstream branch of the contribution fork. The collector reads
# the PR the command names in the upstream repository of the record before
# the controller takes the command; a PR closed without a merge is refused.
#
# The pipeline writes one branch only, the upstream branch of the
# contribution fork. A PR from that branch against the base branch of the
# contribution is one it can work on, when the record holds what upstream
# review works with (`REVIEW_HOLDINGS`): the contribution follows it as it
# follows the PR a human opened from the package (`track_fork_pr`, to
# `upstream_review.waiting_ci_or_review`). Any other PR is one it cannot
# work on, and is tracked for accounting only (`track_upstream_pr`): the
# phase `upstream_tracking` requests no task and answers no review or CI
# failure, and only the merge and the closure of the PR are observed.
TRACKING = "upstream_tracking.idle"
TRACKING_WAIT = "upstream_tracking.waiting_human"
TRACKED_PULL_READ = ("the command names a pull request of the upstream repository of the contribution, which the controller read in this tick "
                     "and found open or merged")
TRACKED_PULL_ON_FORK = ("its head is the upstream branch of the contribution fork and its base is the base branch of the contribution")
TRACKED_PULL_ELSEWHERE = ("its head is not the upstream branch of the contribution fork, its base is not the base branch of the "
                          "contribution, or the record does not hold what upstream review works with")
# What a record holds in upstream review, which a record parked before it
# may lack: the bound upstream, the verified plan and its scope, and the fork.
REVIEW_HOLDINGS = "the bound upstream, the verified plan and its scope, and the fork are recorded"
# The states in which a human names the upstream PR to follow: those of
# upstream review, those that track a PR already, and the park.
TRACK_STATES = ("upstream_review.*", "upstream_tracking.*", "parked.idle")
PR_OPEN_AGAIN = "for pr_closed_unmerged, the upstream PR is observed open again or merged"
REMINDER_KEY = "human_sla_business_days.reminder"
REMINDER_KINDS = ("gate", "human_wait", "locked")

# Guards on the recorded ``pending_human_action``, as (negated, kinds). The
# resumes of a human wait that are guarded by it are mutually exclusive, and
# together they cover every pending action with which the wait is entered.
PENDING_GUARDS: dict[str, tuple[bool, tuple[str, ...]]] = {}
# The field in which an exhaustion that leads to a human wait names the
# counter that the resume from that wait starts again.
PENDING_COUNTER = "pending_human_action.counter"


def _one_of(kinds: tuple[str, ...]) -> str:
    if len(kinds) < 3:
        return " or ".join(kinds)
    return ", ".join(kinds[:-1]) + f", or {kinds[-1]}"


def pending_is(*kinds: str) -> str:
    """The guard that the pending human action is one of ``kinds``."""
    guard = f"pending_human_action is {_one_of(kinds)}"
    PENDING_GUARDS[guard] = (False, kinds)
    return guard


def pending_is_not(*kinds: str) -> str:
    """The guard that the pending human action is none of ``kinds``."""
    guard = f"pending_human_action is not {_one_of(kinds)}"
    PENDING_GUARDS[guard] = (True, kinds)
    return guard


# A refresh requests complete planning again; a fresh task follows it. It
# clears everything the handoff recorded (the fields a return to development
# clears, `_LEAVE_HANDOFF`, and the approval), so no later submission reads a
# clean head, a dispatch of its CI, or a rerun of an earlier one.
_REFRESH_EFFECTS = _E(
    revision="bump", sets=("refresh",),
    clears=("plan_evidence_id", "scope_coverage_complete", "scope_paths", "last_ci_evidence_id", "clean_head_sha", "clean_head_ci_since",
            "clean_head_ci_dispatch", "clean_head_ci_evidence_id", "ci_rerun", "submission_rewrite_id", "handoff_request", "handoff_approval",
            "pending_human_action", "budget.failed_tasks"))
_FLAG_FIELDS = ("paused", "paused_at", "paused_reason", "paused_by", "paused_at_commit")
# The controller resumes a contribution it paused after a processing error
# once, after the pipeline code changed (`resume_pause` from the tick):
# `pause_on_processing_error` records the version of the pipeline code it
# ran (`paused_at_commit`, a tree hash: the SHA-256 of the top-level git tree
# of `HEAD` without `.state`, not a commit id), and an absent one counts as
# changed. A failed
# retry pauses again at the new version; a human `pause` takes the stop over
# and ends the automatic resume.
PAUSED_FOR_ERROR = "paused by the controller after a processing error"
# A task whose run failed before its agent ran, for a step of the pipeline
# that does not depend on the contribution (a gateway that did not start, a
# failed activation), whose agent was answered no request by the model
# provider (it ran no turn) or was ended by a request the provider refused,
# or that no runner ever picked up, failed for the
# pipeline, not for the task: it spends none of the budgets of the task. It is
# held until the pipeline code changes, a human launches the controller, or
# the backoff of a free relaunch passes (30 minutes, 2 hours, 8 hours, at one
# version of the code), and then a fresh task is allocated without a charge.
PIPELINE_FAILURE = "the run of the task failed before its agent for a failure of the pipeline"
NOT_PIPELINE_FAILURE = "the run of the task did not fail before its agent for a failure of the pipeline"
# A task whose run ended, or never started, without a Result the controller
# can use: the run was launched, and it completed without a collected
# Result, or it is not listed `TASK_RUN_START_MINUTES` after the launch.
TASK_RUN_START_MINUTES = 30
TASK_WITHOUT_RESULT = "the run of the task ended, or never started, without a usable Result"
PIPELINE_FAILURE_CLEARED = ("the pipeline code changed since that failure, a human launched the controller, or the backoff of one of its 3 free "
                            "relaunches passed")
PIPELINE_CHANGED = "the pipeline code changed since the pause"
PAUSE_ALLOWED = "not paused, or paused by the controller"
# The guard of the controller's stop after a processing error, and the stops
# set by the controller whose reason the caller states: the engine refuses
# such a stop without one. Every other controller stop names its reason in
# the table.
PROCESSING_ERROR = "an unexpected error while the controller processed this contribution in the tick"
CALLER_REASONS = ("pause_on_processing_error",)
# A stop clears the requested task; a branch its worker run already pushed is
# recorded by head observation. A stop is a transition that sets a flag or
# ends the generation.
STOP_KINDS = ("generation_end", "terminal")
# Clears that take only a part of a field, as (field, the part cleared).
# An accepted pushed Result, or one that answered every question its task
# carried, clears exactly the feedback its task carried.
CARRIED_FEEDBACK = "carried pending_feedback_evidence_ids"
QUALIFIED_CLEARS: dict[str, tuple[str, str]] = {
    CARRIED_FEEDBACK: (
        "pending_feedback_evidence_ids",
        "exactly the ids in `active_task.feedback_evidence_ids`, the pending feedback present when the task was allocated; feedback recorded later "
        "stays pending"),
}
# The pending feedback a task request carries: the ids present at allocation.
# A fresh task for the same task carries the same ids.
TASK_FEEDBACK = "active_task.feedback_evidence_ids"
# The rerun count of the current head. It starts again whenever the recorded
# head changes: on every row of ``RERUN_RESTART_VERBS``.
RERUNS = "budget.reruns"
# The count of agent tasks in a row that did not end well. It starts again,
# as an effect of the row, when tests pass on a head or a plan or a
# submission rewrite is accepted, and when a human asks for complete
# planning again (a refresh, which would otherwise wait again at once after
# a wait for this counter): on every row of ``FAILED_TASKS_RESTART_VERBS``.
# It also starts again when an actionable review is recorded while CI is
# awaited and no failure is recorded for the head
# (``FAILED_TASKS_RESTART_ROWS``): the task that follows answers a review, not
# a failed test. No other row starts it again but the resume that names the
# counter.
FAILED_TASKS = "budget.failed_tasks"
FAILED_TASKS_RESTART_VERBS = ("admit_development", "accept_submission_rewrite",
                              "nominate_for_handoff", "return_for_feedback",
                              "record_upstream_ci_pass", "refresh_planning")
FAILED_TASKS_RESTART_ROWS = (("development.waiting_ci", "record_actionable_review"),
                             ("development.waiting_human", "record_actionable_review"),
                             ("upstream_review.waiting_ci_or_review", "record_actionable_review"))
# The count of failed GitHub calls and reads in a row. A row that confirms
# the effect of a call starts it again.
GITHUB_FAILURES = "budget.github_failures"
PUSHED_VERBS = ("record_pushed_patch", "record_pushed_revision")
# The rows that fold a Result that answered the feedback its task carried:
# an accepted pushed patch or revision, or the answers to questions on the
# development PR.
FEEDBACK_ANSWERING_VERBS = (*PUSHED_VERBS, "answer_feedback")
# The rows that fold a Result whose patch is on the branch but failed a check
# made after the push: the head is recorded, and the contribution returns to
# `fix_needed`.
PUSHED_REJECTED_VERBS = ("reject_pushed_patch", "reject_pushed_revision")
RERUN_RESTART_VERBS = ("record_pushed_patch", "reject_pushed_patch", "record_head_change", "confirm_clean_head")

# Transitions shared by several states. The key under each state names the
# verb and the target.
_REFRESH = Transition(
    _C, REFRESH,
    (EXACT_REVISION, NO_TASK, "development PR and head recorded"),
    _REFRESH_EFFECTS,
    description="Runs complete planning again while keeping the fork and development PR. "
                "Accepted while paused.")
# A task whose run ended, or never started, without a usable Result is a
# failed task like any other: the failure is counted in `failed_tasks` by the
# row taken for it, which is `allocate_task_retry` (a fresh task) while the
# count stays below the limit with this failure and `task_total` remains, and
# `exhaust_failed_tasks` otherwise. A worker run whose push did not land is
# such a task. The engine derives the pending action and its counter from
# the failure (``engine.recovery_exhaustion``).
TASK_RETRY_REMAINS = "failed_tasks remains once this failure is counted, and task_total remains"
RECOVERY_EXHAUSTED = ("the recovery of the failure is exhausted for a task whose run ended without a usable Result: this failure spends "
                      "failed_tasks, or task_total is exhausted")
# The failures whose recovery `exhaust_failed_tasks` ends in a state with a
# requested task, by the fact the caller asserts: the budgets that recover
# it (the first exhausted one is the counter the wait names, so `task_total`
# before `failed_tasks`) and the pending action of the wait.
RECOVERY_FAILURES: dict[str, tuple[tuple[str, ...], str]] = {
    "task_terminal_without_result": (("task_total", "failed_tasks"), "task_failed"),
}
# A set entry ``field=a|b`` takes one of the listed values, which the engine
# derives; a qualified set applies only where its condition holds.
QUALIFIED_SETS: dict[str, str] = {}


def _exhaust_recovery(*failures: str) -> Transition:
    """The row of ``exhaust_failed_tasks`` in a state with a requested task,
    where ``failures`` (facts of ``RECOVERY_FAILURES``) can occur."""
    kinds = [RECOVERY_FAILURES[f][1] for f in failures]
    budgets = tuple(b for f in failures for b in RECOVERY_FAILURES[f][0])
    return Transition(
        _K, None, (RECOVERY_EXHAUSTED,
                   *((NOT_PIPELINE_FAILURE,) if "task_terminal_without_result" in failures
                     else ())),
        _E(task="clear", sets=("pending_human_action=" + "|".join(kinds), PENDING_COUNTER)),
        ("failed_tasks",),
        description="The failure is counted in `failed_tasks` like any other failed task. The "
                    "pending action names the failure, and `pending_human_action.counter` "
                    "the budget it spent: " + "; ".join({
                        "task_terminal_without_result":
                            "`task_failed` for a task whose run ended without a usable Result, "
                            "with `task_total` when that budget is exhausted (also when "
                            "`failed_tasks` is spent too) and `failed_tasks` otherwise; "
                            "a worker run whose push did not land on the branch is such a "
                            "task"}[f] for f in failures)
                    + ". The resume starts that counter again.",
        exhausts=budgets)


_EXHAUST_TASK_RECOVERY = _exhaust_recovery("task_terminal_without_result")
# Guards that decide which transition applies when a task is due. EXCLUSIVE_GUARDS
# lists the combinations that cannot hold together.
TASK_TOTAL_REMAINS = "task_total remains"
TASK_TOTAL_EXHAUSTED = "task_total exhausted"
# A failing CI job recorded for the head decides which row requests the task
# (a repair of the failing job, or a patch or a revision driven by something
# else); it decides no budget.
FAILING_JOB = "a failing CI job is recorded for the head"
NO_FAILING_JOB = "no failing CI job is recorded for the head"
# Where a task is due, it is requested only while `failed_tasks` remains;
# once it is spent, `exhaust_failed_tasks` waits for a human instead.
FAILED_TASKS_REMAINS = "failed_tasks remains"
FAILED_TASKS_EXHAUSTED = "failed_tasks exhausted"
# The guard of the row that starts `failed_tasks` again in a state it keeps.
FAILED_TASKS_COUNTED = "failed_tasks counts at least one task"
# The count of failed GitHub calls and reads of the step the contribution is
# in. A failed call is counted by the pass that made it, and a failed read
# by `record_source_unavailable`; a call exhausts it by the count alone, a
# read also needs the retry window (``SOURCE_READS_MINUTES_KEY``). The
# engine derives the pending action of `exhaust_github_failures` from what
# failed (``engine.github_exhaustion``).
GITHUB_FAILURES_REMAINS = "github_failures remains"
GITHUB_FAILURES_EXHAUSTED = ("github_failures exhausted for the step: the calls of the effect that is due kept failing, or reads of the upstream "
                             "kept failing for the whole retry window")
# The fork and its development branch, which the controller creates before
# planning, in the pass that takes `provision_fork`. The pass creates the fork
# of the bound upstream in the fork organization (or reuses the matching one),
# puts the development branch at the bound base commit (creating it, or
# moving the one an earlier generation left; the branch of a record that
# names its fork is kept as it is), and reads both back.
FORK_READ_BACK = "the fork and its development branch were created or reused in this pass, and the controller read both back"
# A failure of that pass that a later pass may not meet: a read that failed,
# a write whose answer is not a definite refusal, or a fork GitHub has not
# finished creating. An App token that could not be minted is none: it
# fails the controller run.
PROVISIONING_FAILED_TEMPORARILY = ("the fork or its development branch could not be created or read back in this pass, for a cause a later pass may "
                                   "not meet")
# The guard of `require_provisioning_intervention`: a definite failure (the
# repository at the fork's name is not the approved fork, the development
# branch holds other work, GitHub refuses a write), or a temporary one once
# `github_failures` is exhausted (`exhaust_github_failures`).
PROVISIONING_NEEDS_INTERVENTION = "the fork or its development branch cannot be created or reused"
# The pending human actions of that wait.
PROVISIONING_FAILED = "provisioning_failed"
PROVISIONING_EXHAUSTED = "provisioning_exhausted"
# What leaves the submission gate for repair: a CI failure on the candidate
# head takes ``return_for_repair``, and a cancelled job with no such failure
# ``record_ci_cancelled``; an actionable review takes
# ``record_actionable_review`` only when neither is observed. A review
# observed with either is recorded in the same observation by
# ``record_actionable_review`` in ``development.fix_needed``.
CANDIDATE_FAILED = "an executed blocking failure on the candidate head"
CANDIDATE_NOT_FAILED = "no executed blocking failure on the candidate head"
# The same order while CI is awaited in ``development.waiting_ci``: a CI
# failure on the exact head takes ``record_ci_failure``, and a review
# observed with it is recorded in the same observation by
# ``record_actionable_review`` in ``development.fix_needed``, so the repair
# task carries the failing job and the review.
HEAD_FAILED = "an executed blocking failure on the exact head"
HEAD_NOT_FAILED = "no executed blocking failure on the exact head"
# In development a cancelled job is a failure for the repair worker to
# handle: a required job on the exact head that was cancelled, with no
# executed blocking failure, takes ``record_ci_cancelled``, and only a job
# that lost its runner is rerun (``rerun_interrupted_ci``). A job the
# fail-fast strategy of its matrix or a concurrency group cancelled is no
# outcome at all (``ci_evidence.IGNORED_CANCELS``). The submission gate
# reads the same development head, whose CI can start again there, and takes
# the same row. The clean head reruns a cancel, and upstream review ignores it.
HEAD_CANCELLED = ("a required CI job on the exact head was cancelled, for a cause other than the fail-fast strategy of its matrix or a "
                  "concurrency group")
HEAD_NOT_CANCELLED = "no required CI job on the exact head was cancelled for such a cause"
# Every latest pull-request check shown on the PR web UI is complete and CI
# still establishes no verdict: a job a recorded contract requires is absent,
# or no job executed. No later observation changes that, so a human is asked.
# So is CI that never starts: no visible run exists for the head this long after
# the record last changed in `development.waiting_ci` (its development PR
# was confirmed, a resume), when a disabled workflow or
# a trigger filter that skips the PR's base keeps CI from running.
HEAD_CI_START_HOURS = 2
HEAD_CI_MISSING = ("CI on the exact head establishes no verdict and waiting changes nothing: every latest pull-request check shown on the PR web UI "
                   f"is complete (a job the recorded contract requires is absent, or no job executed), or no visible run exists for it "
                   f"{HEAD_CI_START_HOURS} hours after the record last changed in the wait")
HEAD_CI_MISSING_ACTION = "head_ci_missing"
# The outcomes of the submission rewrite task: the trusted deterministic
# check of the rewrite, and the review loop the worker ran on it.
REWRITE_PASSED = ("the rewritten series has the tree of the approved series without its debug commits, every commit passes the upstream-facing "
                  "validation and the attribution check, the series and description satisfy the plan's measurable rules, and its review loop left no "
                  "P0 finding open")
REWRITE_FAILED = ("the rewrite reports the series cannot be shaped without a code change, the rewritten series changes the tree, a commit fails the "
                  "upstream-facing validation or the attribution check, a measurable rule is broken, or its review loop left a P0 finding open")
# The rewritten series is held in the worker run's publication artifact,
# which GitHub keeps 30 days.
REWRITE_EXPIRED = "the publication artifact of the rewritten series expired or expires within a day"
# CI on the clean head of the upstream branch is waited for this long before a human
# is asked: the upstream branch has no pull request, so the project's CI runs on it
# only when the trusted build dispatched its workflow or a push triggers it.
CLEAN_HEAD_CI_WAIT_HOURS = 12
CLEAN_HEAD_CI_MISSING = ("CI on the clean head is not complete, and either no run exists and its workflow cannot be dispatched, or "
                         f"{CLEAN_HEAD_CI_WAIT_HOURS} hours have passed since the wait began")
CLEAN_HEAD_MOVED = "the upstream branch of the fork does not resolve to the clean head"
CLEAN_HEAD_CI_PASSED = ("every required CI job executed and passed on the clean head, or on the candidate head when the clean head has its "
                        "tree or its tree without the workflow changes of the debug commits")
# The automatic part of a submission is one state, `handoff.preparing`. The
# record holds which of its steps are done: the accepted rewrite
# (`submission_rewrite_id`), the clean head read back on the upstream branch
# (`clean_head_sha`), and the CI evidence that passed on it
# (`clean_head_ci_evidence_id`); the posted package leaves the state. On each
# pass the controller does the first step that is not done
# (``submission_step``), and every row of the state is guarded by its step.
SUBMISSION_PREPARING = "handoff.preparing"
# No pull request is open from `riscv64`, in the upstream repository or in
# the fork, as the observation of this tick read it: a refresh of the handoff
# wait leaves the upstream branch as it is, so it is refused while a person
# may be submitting from it. A failed read establishes nothing.
UPSTREAM_BRANCH_FREE = "no pull request is open from the upstream branch, upstream or in the fork"
STEP_REWRITE, STEP_UPSTREAM_BRANCH, STEP_TESTS, STEP_PACKAGE = (
    "rewrite", "upstream_branch", "tests", "package")
SUBMISSION_STEP_ORDER = (STEP_REWRITE, STEP_UPSTREAM_BRANCH, STEP_TESTS, STEP_PACKAGE)
# The fields that record the steps done. Every row that returns a submission
# to development or to planning clears them, so the next `submit_upstream`
# starts at the rewrite.
SUBMISSION_PROGRESS = ("submission_rewrite_id", "clean_head_sha", "clean_head_ci_evidence_id")
REWRITE_DUE = "no submission rewrite is accepted and no task is requested"
REWRITE_REQUESTED = "no submission rewrite is accepted and its task is requested"
REWRITE_ACCEPTED = "a submission rewrite is accepted"
UPSTREAM_BRANCH_DUE = "a submission rewrite is accepted and no clean head is recorded"
CLEAN_HEAD_TESTS_DUE = "a clean head is recorded and its tests have not passed"
PACKAGE_DUE = "the tests of the recorded clean head passed"
# The guard of each step. The rewrite has two: before its task is requested,
# and while it is requested. Two rows that carry different step guards never
# apply together (``excluded``).
SUBMISSION_STEP_GUARDS = {
    REWRITE_DUE: STEP_REWRITE,
    REWRITE_REQUESTED: STEP_REWRITE,
    UPSTREAM_BRANCH_DUE: STEP_UPSTREAM_BRANCH,
    CLEAN_HEAD_TESTS_DUE: STEP_TESTS,
    PACKAGE_DUE: STEP_PACKAGE,
}
# What returns a submission in preparation to development: the reviewed
# series cannot be put on the upstream branch, its tests fail there, or the
# branch no longer holds it.
SUBMISSION_NEEDS_REPAIR = (
    "the reviewed series does not rebuild to the reviewed head, the lease on the upstream branch conflicts, a blocking CI failure on the clean "
    "head, or the upstream branch of the fork does not resolve to the clean head")


def submission_step(record: dict) -> str:
    """The first step of `handoff.preparing` that is not done for
    ``record``: the rewrite, the upstream branch, the tests on the clean
    head, or the package."""
    if not record.get("submission_rewrite_id"):
        return STEP_REWRITE
    if not record.get("clean_head_sha"):
        return STEP_UPSTREAM_BRANCH
    if not record.get("clean_head_ci_evidence_id"):
        return STEP_TESTS
    return STEP_PACKAGE


def in_submission_step(record: dict, step: str) -> bool:
    """Whether ``record`` is in `handoff.preparing` at ``step``."""
    return f"{record.get('phase')}.{record.get('activity')}" == SUBMISSION_PREPARING \
        and submission_step(record) == step


# A task that carries feedback is never answered by a CI rerun.
TASK_WITHOUT_FEEDBACK = "the task carries no feedback"
# Passing CI nominates a head only without pending feedback; with pending
# feedback it makes a task due again, so the feedback is never stranded.
NO_PENDING_FEEDBACK = "no pending actionable feedback"
# The series requirements of the verified plan (the measurable items of its
# contribution guidelines: a path the non-debug commits of the series must
# change) are checked on the exact head before a nomination; unmet ones make
# a development task due with them as feedback, so a nomination is never
# blocked in a wait.
SERIES_REQUIREMENTS_MET = ("every series requirement of the verified plan is met on the exact head, the plan records none, or the series is too "
                           "large to read")
SERIES_REQUIREMENTS_UNMET = "a series requirement of the verified plan is unmet on the exact head"
# What returns passing CI to development: pending feedback, or unmet series
# requirements that become pending feedback (one row, `return_for_feedback`).
FEEDBACK_OR_UNMET = ("pending actionable feedback, or a series requirement of the verified plan "
                     "is unmet on the exact head")
# A published head that has no development PR: the pushed head of a running
# task, the head on the branch in `development.fix_needed`, or the recorded
# head of a record that waits for CI without a PR. While one exists no task
# is requested: the PR is opened first.
DEVELOPMENT_PR_DUE = "a published head has no development PR"
NO_DEVELOPMENT_PR_DUE = "no published head awaits its development PR"
DEVELOPMENT_PR_READ_BACK = "exact development PR readback"
EXCLUSIVE_GUARDS: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    ((NO_DEVELOPMENT_PR_DUE,), (DEVELOPMENT_PR_READ_BACK,)),
    ((TASK_TOTAL_REMAINS,), (TASK_TOTAL_EXHAUSTED,)),
    ((NOT_PIPELINE_FAILURE,), (PIPELINE_FAILURE,)),
    ((NO_FAILING_JOB,), (FAILING_JOB,)),
    ((FAILED_TASKS_REMAINS,), (FAILED_TASKS_EXHAUSTED,)),
    ((TASK_RETRY_REMAINS,), (RECOVERY_EXHAUSTED,)),
    ((CANDIDATE_FAILED,), (CANDIDATE_NOT_FAILED,)),
    ((HEAD_FAILED,), (HEAD_NOT_FAILED,)),
    ((HEAD_CANCELLED,), (HEAD_NOT_CANCELLED,)),
    ((NO_PENDING_FEEDBACK, SERIES_REQUIREMENTS_MET), (FEEDBACK_OR_UNMET,)),
    ((FORK_READ_BACK,), (PROVISIONING_FAILED_TEMPORARILY,)),
    ((FORK_READ_BACK,), (PROVISIONING_NEEDS_INTERVENTION,)),
    ((PROVISIONING_FAILED_TEMPORARILY,), (PROVISIONING_NEEDS_INTERVENTION,)),
)
# States in which two observations could apply to the same input; their
# guards are exclusive, so the order of observation never decides.
EXCLUSIVE_OBSERVATIONS = {
    "handoff.awaiting_submission": ("return_for_repair", "record_actionable_review"),
    "development.waiting_ci": ("nominate_for_handoff", "return_for_feedback"),
}
# Further pairs of observations of one state whose guards are exclusive.
EXCLUSIVE_OBSERVATION_PAIRS = {
    "development.waiting_ci": (("record_ci_failure", "record_actionable_review"),
                               ("record_ci_failure", "record_ci_cancelled"),
                               ("record_ci_cancelled", "rerun_interrupted_ci"),
                               ("record_ci_cancelled", "exhaust_test_reruns")),
    "handoff.awaiting_submission": (("return_for_repair", "record_ci_cancelled"),),
}

_ALLOCATE_TASK_RETRY = Transition(
    _K, None, (TASK_WITHOUT_RESULT, NOT_PIPELINE_FAILURE, TASK_RETRY_REMAINS, UPSTREAM_BOUND),
    _E(revision="bump", task="reallocate"), ("failed_tasks", "task_total"),
    description="A task whose run ended is never launched again; a fresh task is allocated at the next revision. It carries the same feedback ids. "
                "The failure is counted in `failed_tasks` like any other failed task, and the fresh task in `task_total`; the attempt of the task "
                "(`active_task.attempt`) is one more than that of the task it replaces. The row is taken only while the count stays below the "
                "limit with this failure: the failure that reaches the limit takes `exhaust_failed_tasks`.")
_REALLOCATE_AFTER_PIPELINE_FAILURE = Transition(
    _K, None, (TASK_WITHOUT_RESULT, PIPELINE_FAILURE, PIPELINE_FAILURE_CLEARED, UPSTREAM_BOUND), _E(revision="bump", task="reallocate"),
    description="A fresh task is allocated for a task whose run failed before its agent for a failure of the pipeline (or that no runner picked up), "
                "once the pipeline code changed since the failure, a human launched the controller, or the backoff of one of its 3 free relaunches "
                "passed (counted on the task as `pipeline_free`, per version of the code). It charges nothing: the failure was not caused by the "
                "task, so `failed_tasks`, `task_total` and the attempt of the task are unchanged. Until then the record is held as it is: no "
                "row is taken and the failure is reported as an alert. It carries the same feedback ids. A submission rewrite that no independent "
                "review covers (the worker's loop records unavailable reviewers, or the agent's log shows fewer successful reviewer launches than "
                "the rounds it reports) takes it too, at most 3 times before each charged retry (`active_task.review_free`).")
# The replay fences of the review and comment ids a review row recorded, so
# the same comments are not read again.
_PROCESSED_IDS = ("processed_review_ids", "processed_review_comment_ids", "processed_pr_conversation_comment_ids")
_INTERRUPTED = "a required CI job on the exact head was cancelled or lost its runner"
# The effects the controller makes itself, in its own pass, with a token it
# mints for the one fork (``effects``): each reads first, writes only what is
# absent, and reads back, and its row is taken on a matching read-back only.
# A call that failed, or whose read-back did not match, takes no row: it is
# counted in `budget.github_failures` beside the table (``BESIDE_BUDGETS``),
# the next pass starts again from the read, and once the count reaches the
# limit the row into the human wait of the state is taken
# (`exhaust_github_failures`).
# The pending action once the calls that open the development PR of a
# published head are spent: no development PR exists, so
# `development.waiting_ci` cannot be entered; `resume_development` asks for
# it again from `development.fix_needed`.
DEVELOPMENT_PR_NOT_OPENED = "development_pr_not_opened"
DEVELOPMENT_PR_RECORDED = "development PR and head recorded"
# The development PR of a published head, opened from the state the head is
# in before CI is awaited (`development.fix_needed`,
# `development.agent_running`), or in `development.waiting_ci` for a loaded
# record that waits for CI without one.
_OPEN_DEVELOPMENT_PR = Transition(
    _K, None,
    (DEVELOPMENT_PR_READ_BACK,),
    _E(sets=("fork.pr_number",), clears=(GITHUB_FAILURES, "ci_bootstrap_head")),
    description="The controller opens the development PR of a published head that has none "
                "(`POST /repos/{fork}/pulls`): in `development.agent_running` once it reads "
                "a pushed head on the branch, in `development.fix_needed` for a head on the "
                "branch that no PR shows, and in `development.waiting_ci` for a loaded record "
                "that waits for CI on a head without a PR. It first looks for an open "
                "same-fork PR from the development branch to the base that carries this "
                "contribution's marker and adopts it, writing nothing; otherwise it creates "
                "the PR. Either way it reads the PR back, and this row is taken only when "
                "the PR is open, carries the marker, and shows the head the controller read "
                "on the branch. It records the PR number and starts `github_failures` again; "
                "the revision is kept. A failed call takes no row and is counted in "
                "`github_failures`; the next pass reads again, so a PR an unclear call created "
                "is adopted, never created twice.")
# The pending actions of the wait `exhaust_github_failures` leads to, by what
# kept failing; each row lists the ones that can fail in its state.
GITHUB_FAILURE_NOTES = {
    BASE_BRANCH_UNAVAILABLE:
        "`base_branch_unavailable` when reads of the upstream kept failing for the whole "
        "retry window (`retries.source_unavailable_minutes` since the first counted failure, "
        "and the count reached), most of them for the base branch",
    UPSTREAM_UNAVAILABLE:
        "`upstream_unavailable` when most of those failed reads could not read the repository "
        "itself (deleted, made private, or no longer readable with the token)",
    PROVISIONING_EXHAUSTED:
        "`provisioning_exhausted` when the fork or its development branch could not be "
        "created or read back, for a temporary cause, in as many passes as the limit",
    DEVELOPMENT_PR_NOT_OPENED:
        "`development_pr_not_opened` when no development PR could be opened for the published "
        "head: `resume_development` returns to `development.fix_needed`, where the controller "
        "opens it again (a PR that an unclear call created is adopted)",
    "upstream_branch_failed":
        "`upstream_branch_failed` when the upstream branch could not be written or read back",
    "submission_comment_failed":
        "`submission_comment_failed` when the submission package could not be posted or read "
        "back",
}


def _exhaust_github_failures(*kinds: str, task: str = "keep", note: str = "") -> Transition:
    """The row of ``exhaust_github_failures`` in a state where the calls or
    reads behind the pending actions ``kinds`` can fail."""
    reads = BASE_BRANCH_UNAVAILABLE in kinds
    return Transition(
        _K, None, (GITHUB_FAILURES_EXHAUSTED,),
        _E(task=task, sets=("pending_human_action=" + "|".join(kinds),
                            f"{PENDING_COUNTER}=github_failures")),
        description="The pending action names what kept failing: "
                    + "; ".join(GITHUB_FAILURE_NOTES[k] for k in kinds) + "."
                    + (" The event records how many failures were counted, since when, how "
                       "many of them were reads that could not read the repository itself, and "
                       "the last error. The upstream is still read on every tick, and once it "
                       "can be read again a wait that failed reads caused ends without a human "
                       "(`resume_upstream_read`); a resume reads it again at once."
                       if reads else "")
                    + note,
        exhausts=("github_failures",))


_RERUN_INTERRUPTED_CI = Transition(
    _O, None, (_INTERRUPTED, "test_reruns remains"),
    _E(sets=("ci_rerun",)),
    charges=("test_reruns",),
    description="The interrupted jobs are rerun on the exact head, and for no other "
                "conclusion. The row records the runs that hold an interrupted job and the "
                "attempt each is at (`ci_rerun`); the next pass of the controller reads each "
                "run, requests `rerun-failed-jobs` for one that is still at that attempt, "
                "and reads the new attempt back, which it records beside the table. Nothing "
                "is decided from CI on the head until then. A rerun that fails or is not "
                "read back clears `ci_rerun`, and the next observation of the interrupted "
                "jobs takes this row again within the budget.")
_EXHAUST_TEST_RERUNS = Transition(
    _O, None, (_INTERRUPTED, "test_reruns exhausted"),
    _E(sets=("pending_human_action=ci_interrupted", f"{PENDING_COUNTER}=test_reruns"),
       clears=("ci_rerun",)),
    description="The tests of the head were rerun as often as `test_reruns` allows, whoever asked for the reruns, and a required job was "
                "interrupted again.",
    exhausts=("test_reruns",))
_LEAVE_HANDOFF = ("clean_head_sha", "clean_head_ci_since", "clean_head_ci_dispatch",
                  "clean_head_ci_evidence_id", "ci_rerun", "submission_rewrite_id",
                  "handoff_request", "pending_human_action")
# The effect of a return to development with no CI verdict: the recorded CI
# evidence is kept. A return for a CI failure also records its evidence.
_RETURN_FOR_REPAIR = _E(revision="bump", clears=_LEAVE_HANDOFF)
_FEEDBACK_NOTE = " The task request carries the pending feedback ids present at allocation (`active_task.feedback_evidence_ids`)."
_PUSHED_NOTE = ("The task is counted in `failed_tasks` until tests pass on a head: passing CI starts the counter again, and so does an "
                "actionable review recorded while no failure is recorded for the head; a head whose tests fail leaves the count as it is, so "
                "the repairs that follow add to it. ")
_RESUME_EFFECTS = _E(revision="bump", clears=("pending_human_action",))
_RESTART_NOTE = ("When an exhausted budget caused the wait, the resume starts again the one counter named in `pending_human_action.counter`, and no "
                 "other. The event records the actor, the named counter, and its count at that point.")
_SCOPE_GRANT_NOTE = ("The resume may grant the scope of the write tasks that follow: `paths=` names exact paths they may change "
                     "beyond the admitted scope, and `operations=` the history operations they may use in addition to their own "
                     "(`rewrite` for a revision of the upstream PR). It is recorded as `scope_grant`, which only these fields of a "
                     "command of the command authority set; a resume that names neither keeps the recorded grant, and a new "
                     "generation clears it.")


_RESUME_CI = _E(revision="bump", clears=("pending_human_action", "ci_bootstrap_head"),
                restarts=("test_reruns",))
_RESUME_CI_NOTE = ("CI on the published head is awaited again; no fresh task is requested. After "
                   "`ci_interrupted` it starts `test_reruns` (`budget.reruns`) "
                   "again for the head, and the first observation after it reruns the "
                   "interrupted jobs on the exact head through `rerun_interrupted_ci`, charging "
                   "the restarted counter. After `head_ci_missing` no counter starts again: CI on the "
                   "head is observed again, the resume clears `ci_bootstrap_head`, so the controller "
                   "configures the inherited workflows and starts CI on the head once more while it "
                   "has no run, and `require_head_ci` is taken again while CI still "
                   "establishes no verdict. " + _RESTART_NOTE)


def _guarded(t: Transition, *guards: str) -> Transition:
    """``t`` with ``guards`` added: where a task is due, a spent `task_total`
    is exhausted first (`exhaust_task_total`)."""
    from dataclasses import replace

    return replace(t, guard=(*t.guard, *guards))


def _replace_effects(t: Transition, **changes) -> Transition:
    """``t`` with the effects ``changes`` replace."""
    from dataclasses import replace

    return replace(t, effects=replace(t.effects, **changes))


def _in_development(t: Transition) -> Transition:
    """The shared transition ``t`` for interrupted CI as a row of
    `development.waiting_ci`, where only a job that lost its runner is
    rerun: a cancelled job takes ``record_ci_cancelled``."""
    from dataclasses import replace

    return replace(t, guard=(*t.guard, HEAD_NOT_CANCELLED),
                   description=t.description + " In development only a job that lost its runner is rerun here: a cancelled "
                                               "job takes `record_ci_cancelled`.")


def _in_step(step: str, t: Transition) -> Transition:
    """The shared transition ``t`` as a row of `handoff.preparing`, guarded
    by its step."""
    from dataclasses import replace

    return replace(t, guard=(step, *t.guard))


def _resume_restarting(*budgets: str) -> Effects:
    """The effects of the resume of a human wait that one exhausted budget caused."""
    return _E(revision="bump", clears=("pending_human_action",), restarts=budgets)
_CLARIFICATION_NOTE = (
    "The worker needs a decision that only a human can take (a failure the series does not cause, scope or maintainer intent that is unclear): its "
    "question, with the options it offers, is stored as `worker_question` evidence and posted on the tracking issue, and the task is cleared. "
    "Nothing is charged: the question is not a failed task, so `failed_tasks` is not spent while a human is asked. The human answers in a "
    "comment of the tracking issue, which the next task carries as steering, then posts the resume, which requests a new task; the pending feedback "
    "is kept.")
DEVELOPMENT_PROPOSAL_REJECTED = (
    "the proposal is rejected for the current revision, the worker reports it is blocked, or the worker reports a failure not caused by the patch "
    "and either test_reruns is exhausted or the task carries feedback")
REVISION_PUSHED = "the upstream branch head the controller reads is the head the Result names, and the checks made after the push passed"
REVISION_PUSHED_REJECTED = ("the upstream branch head the controller reads is the head the Result names, and a check made after the push failed or "
                            "did not run")
REVISION_BRANCH_MOVED = "the Result is stale, and the upstream branch head the controller reads is not the recorded head"
PATCH_PUSHED = "the branch head the controller reads is the head the Result names, and the checks made after the push passed"
PATCH_PUSHED_REJECTED = "the branch head the controller reads is the head the Result names, and a check made after the push failed or did not run"
CLARIFICATION_NEEDED = "the worker asks a question that only a human can answer (`needs_clarification`)"
# Every comment on the development PR is feedback; the worker of the task that
# carries it judges whether it asks a question or a change, and answers a
# question on the development PR without changing the branch.
FEEDBACK_ANSWERED = "the worker answers every feedback item the task carried and changes nothing (`answered`)"
TASK_WITH_FEEDBACK = "the task carries feedback"
_ADMISSION = "verified plan decision develop, or verified plan decision park and a recorded admission_override"
NO_REFRESH = "no refresh recorded"
PATCH_SCOPE_COMPLETE = (f"the admitted scope names an admission class and 1 to {SCOPE_PATHS_MAX} safe `scope_paths`, and a plan's own scope matches "
                        "every path of its `path_coverage`")
# The trusted confirmation of a decision close: the reconciler reads PyPI
# itself, since `closed.idle` is final and the plan is worker output. PyPI is
# the one registry it reads, so a project not released there is never closed
# by its plan.
CLOSE_CONFIRMED = ("PyPI serves riscv64 for the latest release of every distribution, and each PyPI project names the upstream repository: a riscv64 "
                   "wheel, or pure-Python wheels only")
PLAN_REJECTED = "the Result has no plan, the plan is invalid, its decision is not develop, park, or close, or PyPI does not confirm a decision close"


# Removing the intake label withdraws a request that has requested no task,
# before planning and in `planning.idle`, where its planning task is allocated.
# A request that returned there by a refresh worked on its fork already and
# is not withdrawn; the fork a request got before planning is left as it is.
_WITHDRAW_REQUEST = Transition(
    _O, None, ("intake label removed", "no task requested", "no plan", NO_REFRESH), _E(sets=("terminal_reason=withdrawn",), clears=_FLAG_FIELDS),
    description="The fork and the development branch the request got before planning are left as they are: nothing here deletes a repository or a "
                "branch.")

LIFECYCLE: dict[str, State] = {
    "queued.idle": State(
        "auto_wait", True, False,
        "An accepted request is recorded; nothing has started. The controller reads the upstream and binds it, then provisions the fork.",
        transitions={
            ("begin_provisioning", "queued.provisioning"): Transition(
                _K, None, (UPSTREAM_BOUND, NOT_PAUSED),
                description="Taken in the first pass that processes the bound request. The fork "
                            "is created by a later pass, from the committed "
                            "`queued.provisioning`: two transitions, written in two commits."),
            ("withdraw_request", "closed.idle"): _WITHDRAW_REQUEST,
        }),
    "queued.provisioning": State(
        "auto_wait", True, False,
        "The controller creates the fork and the development branch here, itself, before the planner runs: planning does not start without them.",
        transitions={
            ("provision_fork", "planning.idle"): Transition(
                _K, None,
                (FORK_READ_BACK, UPSTREAM_BOUND, NOT_PAUSED),
                _E(sets=("fork", "workflows_to_disable"), clears=(GITHUB_FAILURES,)),
                description="In one pass, the controller creates the fork of the bound upstream "
                            "in the fork organization (`POST /repos/{upstream}/forks`, with its "
                            "tags), waits "
                            "in its run, for at most 15 minutes, until the fork answers with its "
                            "git data, sets its Actions to read-only "
                            "and disables the inherited workflows that must not run, creates the "
                            "development branch `riscv64-dev` at the bound base commit "
                            "(`POST /repos/{fork}/git/refs`), and reads the fork and the branch "
                            "back. No agent and no other workflow takes part. A matching fork "
                            "is reused: the fork of the bound upstream under the expected name. "
                            "A `riscv64-dev` that an earlier generation or an earlier request "
                            "left there at another head is moved to the bound base commit, and "
                            "the event names the head it had (`replaced_head`); it is not moved "
                            "while the record of another contribution that is neither parked nor "
                            "closed names the fork. For a request that returns here by a "
                            "refresh, the fork and the branch its record names are kept, "
                            "whatever the branch head, with the recorded head and development "
                            "PR. The "
                            "row records the fork, and the workflows that must not run and that "
                            "GitHub has not registered yet (`workflows_to_disable`), and starts `github_failures` again. Every "
                            "accepted request gets a fork, also one its plan later parks or "
                            "closes."),
            ("record_provisioning_failure", SELF): Transition(
                _K, None,
                (PROVISIONING_FAILED_TEMPORARILY, GITHUB_FAILURES_REMAINS, NOT_PAUSED),
                charges=("github_failures",),
                description="The request stays, and the next pass of the controller tries again: a fork or a branch an earlier pass created is "
                            "reused. An App token that could not be minted is no such failure: it fails the controller run, which never uses the "
                            "workflow token in its place."),
            ("require_provisioning_intervention", "queued.waiting_human"): Transition(
                _K, None,
                (PROVISIONING_NEEDS_INTERVENTION, NOT_PAUSED),
                _E(sets=(f"pending_human_action={PROVISIONING_FAILED}",)),
                description="A definite failure takes the row at once, with the pending action "
                            f"`{PROVISIONING_FAILED}`, its closed failure code, and no counter: "
                            "the repository at the fork's name is not the approved fork (how it "
                            "clashes is recorded), the development branch holds work the record "
                            "does not name, the upstream changed, or GitHub refuses a write. A "
                            "temporary failure is counted in `github_failures` "
                            "(`record_provisioning_failure`), and its exhaustion takes "
                            "`exhaust_github_failures`."),
            ("withdraw_request", "closed.idle"): _WITHDRAW_REQUEST,
        }),
    "planning.idle": State(
        "auto_wait", True, False,
        "Planning is due on a request whose fork and development branch exist; the controller allocates a planning task.",
        transitions={
            ("dispatch_planning", "planning.agent_running"): Transition(
                _K, None,
                (FAILED_TASKS_REMAINS, TASK_TOTAL_REMAINS, NOT_PAUSED,
                 UPSTREAM_BOUND),
                _E(task="allocate"), ("task_total",)),
            ("exhaust_task_total", "planning.waiting_human"): Transition(
                _K, None, (TASK_TOTAL_EXHAUSTED,), _E(sets=("pending_human_action=task_budget_exhausted", f"{PENDING_COUNTER}=task_total")),
                exhausts=("task_total",)),
            ("exhaust_failed_tasks", "planning.waiting_human"): Transition(
                _K, None, (FAILED_TASKS_EXHAUSTED, TASK_TOTAL_REMAINS),
                _E(sets=("pending_human_action=planning_failed", f"{PENDING_COUNTER}=failed_tasks")),
                description="As many planning tasks in a row as `failed_tasks` allows ended without an accepted plan (a rejected plan, or a "
                            "run without a usable Result): no planning task is requested, and a human corrects the cause and resumes.",
                exhausts=("failed_tasks",)),
            ("withdraw_request", "closed.idle"): _WITHDRAW_REQUEST,
        }),
    "planning.agent_running": State(
        "running", False, False, "A planning task is requested or running and will return a plan.",
        transitions={
            ("exhaust_failed_tasks", "planning.waiting_human"): _EXHAUST_TASK_RECOVERY,
            ("allocate_task_retry", SELF): _ALLOCATE_TASK_RETRY,
            ("reallocate_after_pipeline_failure", SELF): _REALLOCATE_AFTER_PIPELINE_FAILURE,
            ("reject_plan", "planning.idle"): Transition(
                _R, None, (PLAN_REJECTED,), _E(revision="bump", task="clear"), ("failed_tasks",),
                "Trusted validation rejects the Result; a new planning run is due while `failed_tasks` remains, and "
                "`exhaust_failed_tasks` waits for a human from `planning.idle` once it is spent."),
            ("admit_development", "development.fix_needed"): Transition(
                _R, None, (_ADMISSION, PATCH_SCOPE_COMPLETE),
                _E(revision="bump", task="clear",
                   sets=("plan_evidence_id", "admission_class", "scope_paths", "scope_coverage_complete", "pending_feedback_evidence_ids"),
                   clears=("refresh", "admission_override", FAILED_TASKS)),
                description="An accepted plan starts `failed_tasks` again. "
                            "The pending feedback is kept, but for the `series_requirements` evidence among it: that was measured against the "
                            "plan this one replaces, so it is dropped, and the head is measured against the admitted plan when CI passes. "
                            "The fork and the development branch exist since `provision_fork`, so the first patch task is due at once. The scope of "
                            "the patch is checked here: a plan whose scope is incomplete takes `reject_plan`. `scope_coverage_complete` records "
                            "whether the admitted scope matches every path of the plan's `path_coverage`: always true for a plan's own scope, and "
                            "for an admission override whatever the human's paths cover. A refreshed planning takes the same row and returns to the "
                            "fork, the head and the development PR its record names."),
            ("park_planning", "parked.idle"): Transition(
                _R, None, ("verified plan decision park", "no admission_override recorded"),
                _E(task="clear", sets=("parked_reason", "previous_phase"))),
            ("close_planning", "closed.idle"): Transition(
                _R, None, ("verified plan decision close", CLOSE_CONFIRMED), _E(task="clear", sets=("terminal_reason",), clears=_FLAG_FIELDS),
                description="The reconciler reads PyPI itself; `terminal_reason` is `already_released` when a riscv64 wheel is published, else "
                            "`no_work`. A project that is not released on PyPI is never closed by its plan: it is parked with the evidence. A "
                            "recorded `admission_override` is not applied against a decision close; the reply states so."),
        }),
    "planning.waiting_human": State(
        "human_wait", False, False, "Planning recovery or a budget is exhausted; a human corrects the cause and resumes.",
        transitions={
            ("resume_planning", "planning.idle"): Transition(
                _C, RESUME,
                (EXACT_REVISION,),
                _resume_restarting("task_total", "failed_tasks", "github_failures"),
                description=_RESTART_NOTE),
        }),
    "queued.waiting_human": State(
        "human_wait", False, False,
        "The fork or its development branch could not be created or reused before planning; a human corrects the cause and resumes, or parks. The "
        "resume returns to `queued.idle`, where the controller tries again.",
        transitions={
            ("resume_provisioning", "queued.idle"): Transition(
                _C, RESUME,
                (EXACT_REVISION, "the prerequisite is corrected"),
                _resume_restarting("github_failures"),
                description=_RESTART_NOTE + " The authorized `/upstreaming resume` is the "
                            "statement that the prerequisite is corrected: the controller "
                            "establishes it for every pending action the pipeline writes in this "
                            "wait, and for no other, which only `park` leaves."),
        }),
    "development.agent_running": State(
        "running", False, True,
        "A patch task is requested or running, or its Result is being verified. The worker implements the patch, reviews it in its own run with a "
        "review loop on the `subagent` tool of `pi-subagents` (at most 3 rounds of fresh reviewers), and its run pushes the commits to the "
        "development branch of the fork. The controller accepts the Result when the branch head it reads is the head the Result names; a pushed head "
        "that fails a check made after the push returns to `development.fix_needed`.",
        transitions={
            ("exhaust_failed_tasks", "development.waiting_human"): _EXHAUST_TASK_RECOVERY,
            ("allocate_task_retry", SELF): _ALLOCATE_TASK_RETRY,
            ("reallocate_after_pipeline_failure", SELF): _REALLOCATE_AFTER_PIPELINE_FAILURE,
            ("record_pushed_patch", "development.waiting_ci"): Transition(
                _R, None,
                (PATCH_PUSHED, DEVELOPMENT_PR_RECORDED),
                _E(task="clear", sets=(RERUNS,), clears=(CARRIED_FEEDBACK,)), ("failed_tasks",),
                description=_PUSHED_NOTE + "The pushed patch answers exactly the feedback its task "
                            "carried; feedback recorded while the task ran stays pending. The "
                            "worker run pushed it to `riscv64-dev`, each commit created again "
                            "through the Git Data API of the fork, which GitHub signs, with the "
                            "tree and message the worker committed, and the controller read the "
                            "branch head and found the signed head the Result names. The checks "
                            "made after the push passed: the review loop ended with no P0 finding "
                            "open, the riscv64 reproduction is recorded, and the commits meet the "
                            "commit rules and the admitted scope. The first pushed patch has no "
                            "development PR yet: it is opened here (`open_development_pr`), "
                            "and the Result is folded once the PR is recorded. The new head is "
                            "recorded by the observation of `development.waiting_ci` "
                            "(`record_head_change`). The report of the task, with its review "
                            "loop, is stored as `worker_report` evidence."),
            ("reject_pushed_patch", "development.fix_needed"): Transition(
                _R, None, (PATCH_PUSHED_REJECTED, DEVELOPMENT_PR_RECORDED),
                _E(revision="bump", task="clear", sets=("fork.head_sha", RERUNS), clears=("clean_head_sha", "last_ci_evidence_id")), ("failed_tasks",),
                "The patch is on the branch, at the head the Result names, but a check made after the push failed: its review loop is missing or "
                "left a P0 finding open, no reviewer launch bears it out, the riscv64 reproduction is not recorded, a commit breaks the commit "
                "rules, the delivered series is not the pushed commits, or a path leaves the admitted scope. A push the push job reports as failed "
                "that the controller finds on the branch takes this row too: it landed and its checks did not run. The pushed head is recorded, so "
                "it is not a human push, and the next repair task starts from it. As for a patch the checks accept, the development PR of a first "
                "pushed head is opened before the Result is folded (`open_development_pr`), so the rejected head goes to a repair and never "
                "to the CI wait. The pending feedback is kept, and the stage and reason of the "
                "check are stored with the report as `worker_report` evidence, which the history of the repair carries; a report that is missing or "
                "invalid never keeps the row from being taken."),
            ("reject_patch_proposal", "development.fix_needed"): Transition(
                _R, None, (DEVELOPMENT_PROPOSAL_REJECTED,), _E(revision="bump", task="clear", clears=("clean_head_sha",)),
                ("failed_tasks",),
                "The pending feedback is kept. The worker's report and patch are kept for the history of the later tasks. A Result that pushed "
                "nothing is rejected here: a malformed proposal, a blocked worker, or a failure not caused by the patch that no rerun answers.",
                exhausts=("test_reruns",)),
            ("require_clarification", "development.waiting_human"): Transition(
                _R, None, (CLARIFICATION_NEEDED,), _E(task="clear", sets=("pending_human_action=answer_question",)), description=_CLARIFICATION_NOTE),
            ("answer_feedback", "development.waiting_ci"): Transition(
                _R, None, (FEEDBACK_ANSWERED, TASK_WITH_FEEDBACK, DEVELOPMENT_PR_RECORDED),
                _E(task="clear", clears=(CARRIED_FEEDBACK,)),
                description="Every comment on the development PR is feedback, a question included, and the worker of the task that carries it "
                            "judges what each one asks. When every item asks a question, the worker answers each one and changes nothing; its "
                            "run posts each answer as a reply under the comment, as it posts the responses of a pushed patch, and leaves the "
                            "thread open. The feedback the task carried is answered, so it is no longer "
                            "pending; the head, the revision and its CI evidence are kept, and CI on the head is observed again, so a head "
                            "whose tests passed returns to the submission gate (`nominate_for_handoff`). Nothing is charged: the task did not "
                            "fail. An item that asks for a change is made in a patch, and the patch answers the questions of the same task "
                            "(`record_pushed_patch`). The report of the task is stored as `worker_report` evidence."),
            ("discard_stale_patch", "development.fix_needed"): Transition(
                _R, None, ("the proposal no longer applies to the fork head",), _E(revision="bump", task="clear"),
                description="The branch moved away from the head the task started from before the worker run pushed, or after it: the branch head "
                            "the controller reads is neither. The pending feedback is kept, and the worker's report and patch are kept for the "
                            "history of the later tasks. A head that moved while the task ran is not recorded in this state; `record_head_change` "
                            "records it from `development.fix_needed`."),
            ("request_ci_rerun", "development.waiting_ci"): Transition(
                _R, None,
                ("the worker reports a failure not caused by the patch", TASK_WITHOUT_FEEDBACK, "test_reruns remains", DEVELOPMENT_PR_RECORDED),
                _E(task="clear", clears=("last_ci_evidence_id",)), ("test_reruns", "failed_tasks"),
                "The repair worker classifies the failure; the failed jobs are rerun on the exact head, and the head and revision are kept. The task "
                "did not end in a head whose tests pass, so it counts in `failed_tasks` until they do. A rerun "
                "answers no feedback, so a task that carries feedback never takes this row: the same outcome counts as `reject_patch_proposal`. The "
                "worker run requests the rerun on the exact head with a token of its own and reads back the new attempt before the row is taken. A "
                "rerun that cannot be requested or read back leaves the task without a usable Result (`allocate_task_retry`, `exhaust_failed_tasks`). "
                "The report of the task is stored as `worker_report` evidence."),
            # The first pushed patch has no development PR yet: it is opened
            # here, and its Result is folded once the PR is recorded.
            ("open_development_pr", SELF): _OPEN_DEVELOPMENT_PR,
            ("exhaust_github_failures", "development.waiting_human"): _exhaust_github_failures(
                DEVELOPMENT_PR_NOT_OPENED, task="clear"),
        }),
    "development.waiting_ci": State(
        "auto_wait", False, True,
        "A patch is published to the development PR; CI and review evaluate the exact head. "
        "Passing CI nominates the head, or returns to `development.fix_needed` while actionable "
        "feedback is pending or a series requirement of the plan is unmet, as a failed or cancelled job "
        "does; passing CI while a rerun of interrupted jobs is still to be requested keeps the contribution here. The "
        "controller opens the development PR of the published head itself, and starts CI on a "
        "head that got no run.",
        transitions={
            ("record_ci_failure", "development.fix_needed"): Transition(_O, None, (HEAD_FAILED,), _E(sets=("last_ci_evidence_id",))),
            ("record_ci_cancelled", "development.fix_needed"): Transition(
                _O, None, (HEAD_CANCELLED, HEAD_NOT_FAILED), _E(sets=("last_ci_evidence_id",)),
                description="A cancelled job is a failure the repair worker handles: no runner took it (GitHub had no hosted runner "
                            "free), GitHub does not offer the runner it asks for, or the cause is not known. The evidence records "
                            "the cause of each cancel, read from the annotations of the job, and the repair task names the "
                            "cancelled jobs and their causes in its history. The worker disables the jobs that got no runner on "
                            "the fork in a `{debug}` commit, fixes a cancel the series causes, or reports a failure not caused "
                            "by the patch, which reruns the jobs (`request_ci_rerun`). A job the fail-fast strategy of its matrix "
                            "or a concurrency group cancelled is no outcome and never takes this row."),
            ("rerun_interrupted_ci", SELF): _in_development(_RERUN_INTERRUPTED_CI),
            ("exhaust_test_reruns", "development.waiting_human"): _in_development(_EXHAUST_TEST_RERUNS),
            ("require_head_ci", "development.waiting_human"): Transition(
                _O, None,
                (HEAD_CI_MISSING,),
                _E(sets=(f"pending_human_action={HEAD_CI_MISSING_ACTION}",)),
                description="The latest pull-request checks shown on the PR web UI are complete "
                            "and cannot establish a verdict, or no visible run exists for the head "
                            f"{HEAD_CI_START_HOURS} hours after the record last changed in "
                            "the wait (a workflow of the fork is disabled, or its trigger "
                            "filters skip the development PR's base), so waiting longer "
                            "changes nothing: the pending action names the problems (a job "
                            "the recorded contract requires is absent, no job executed, or "
                            "which workflows exist, which are disabled and why, and which "
                            "filters skip the base), and a human fixes the cause (the "
                            "contract, the workflow, or the CI run) and resumes, which "
                            "observes CI on the head again, with the wait for a first run "
                            "counted from the resume. Runs still in progress, and a head "
                            "with no run for less than that, keep the wait."),
            ("open_development_pr", SELF): _OPEN_DEVELOPMENT_PR,
            ("record_actionable_review", "development.fix_needed"): Transition(
                _O, None, ("authorized actionable review feedback", HEAD_NOT_FAILED),
                _E(revision="bump", sets=("pending_feedback_evidence_ids",) + _PROCESSED_IDS, clears=(FAILED_TASKS,)),
                description="The review is recorded as pending feedback, and `failed_tasks` starts again: the task that follows answers a "
                            "review, not a failed test. When CI also failed on the exact head, `record_ci_failure` applies instead, "
                            "and the review is recorded in the same observation by `record_actionable_review` in `development.fix_needed`, so the "
                            "repair task carries the failing job and the review."),
            ("record_head_change", SELF): Transition(
                _O, None, ("the observed fork head differs from the recorded head",),
                _E(revision="bump", sets=("fork.head_sha", RERUNS), clears=("last_ci_evidence_id",))),
            ("record_pr_mismatch", "development.waiting_human"): Transition(
                _O, None, ("the observed development PR does not match the recorded fork, ref, or PR, or is closed",),
                _E(sets=("pending_human_action=development_pr_mismatch",))),
            ("exhaust_github_failures", "development.waiting_human"): _exhaust_github_failures(
                DEVELOPMENT_PR_NOT_OPENED),
            ("nominate_for_handoff", "handoff.awaiting_submission"): Transition(
                _O, None,
                ("every required CI job executed and passed on the exact head",
                 NO_PENDING_FEEDBACK, SERIES_REQUIREMENTS_MET, "no requested task", "development PR and head recorded"),
                _E(sets=("last_ci_evidence_id", "handoff_request",
                        "pending_human_action=submit_upstream"), clears=(FAILED_TASKS,)),
                description="Tests pass on the head, so `failed_tasks` starts again."),
            ("return_for_feedback", "development.fix_needed"): Transition(
                _O, None,
                ("every required CI job executed and passed on the exact head", FEEDBACK_OR_UNMET,
                 "no requested task"),
                _E(revision="bump", sets=("last_ci_evidence_id", "pending_feedback_evidence_ids"), clears=(FAILED_TASKS,)),
                description="CI passed on the exact head while actionable feedback is still pending (a push while a task was due for a review, or "
                            "feedback the published task did not carry), or the series does not meet a series requirement of the verified plan (a "
                            "path its non-debug commits must change, such as a changelog entry): the passing evidence is recorded, the unmet "
                            "requirements are recorded as `series_requirements` evidence and join the pending feedback, and a task is due again, so "
                            "`request_patch` requests a repair that carries the feedback. The pending feedback is kept; only a published Result "
                            "clears it. Nothing is charged here, and `failed_tasks` starts again, since tests pass on the head: the tasks that follow "
                            "are bounded by `failed_tasks` and `task_total`."),
            ("refresh_planning", "queued.idle"): _REFRESH,
        }),
    "development.fix_needed": State(
        "auto_wait", True, True,
        "A development task is due: the fork is ready for a first patch, or a CI failure, a cancelled CI job, actionable review, passing CI with "
        "feedback still pending, "
        "rejected proposal, refreshed plan, or a resume needs a bounded repair. It is the only state in which a patch task is requested, so none is "
        "requested before `admit_development`.",
        transitions={
            ("request_patch", "development.agent_running"): Transition(
                _K, None,
                (NO_FAILING_JOB, "write admission",                  FAILED_TASKS_REMAINS, TASK_TOTAL_REMAINS, NOT_PAUSED,
                 UPSTREAM_BOUND, NO_DEVELOPMENT_PR_DUE),
                _E(task="allocate", sets=(TASK_FEEDBACK,)), ("task_total",),
                "Covers the first patch, the patch after a rejected proposal, and a repair driven only by review feedback." + _FEEDBACK_NOTE),
            ("request_repair", "development.agent_running"): Transition(
                _K, None,
                (FAILING_JOB, "write admission",                  FAILED_TASKS_REMAINS, TASK_TOTAL_REMAINS, NOT_PAUSED,
                 UPSTREAM_BOUND, NO_DEVELOPMENT_PR_DUE),
                _E(task="allocate", sets=(TASK_FEEDBACK,)),
                ("task_total",),
                "A repair of the failing CI job recorded for the head. The request charges `task_total` only: the task that pushed the failing "
                "head was counted in `failed_tasks` when its Result was folded." + _FEEDBACK_NOTE),
            ("exhaust_failed_tasks", "development.waiting_human"): Transition(
                _K, None,
                (FAILED_TASKS_EXHAUSTED, TASK_TOTAL_REMAINS, NO_DEVELOPMENT_PR_DUE),
                _E(sets=("pending_human_action=repair_budget_exhausted", f"{PENDING_COUNTER}=failed_tasks")),
                description="As many tasks in a row as `failed_tasks` allows ended without a head whose tests pass, whatever each failed for (a "
                            "rejected proposal, a pushed head whose checks or tests failed, a run without a usable Result). Exhaustion of "
                            "`task_total` takes `exhaust_task_total` first. No planning runs again on its "
                            "own: the human comments on the tracking issue and posts `/upstreaming resume`, which starts the counter again and "
                            "requests a task that carries the comment as steering, or posts `/upstreaming refresh`, which runs complete planning "
                            "again.",
                exhausts=("failed_tasks",)),
            ("exhaust_task_total", "development.waiting_human"): Transition(
                _K, None, (TASK_TOTAL_EXHAUSTED,), _E(sets=("pending_human_action=task_budget_exhausted", f"{PENDING_COUNTER}=task_total")),
                exhausts=("task_total",),
                description="The reply states the number of task allocations spent in this generation and names both `/upstreaming resume`, which "
                            "starts `task_total` again, and `/upstreaming park`."),
            ("record_head_change", "development.waiting_ci"): Transition(
                _O, None, ("the observed fork head differs from the recorded head", DEVELOPMENT_PR_RECORDED),
                _E(revision="bump", sets=("fork.head_sha", RERUNS), clears=("last_ci_evidence_id",)),
                description="A push to the development branch while a task is due (a human push): the new head is recorded and CI is awaited for it, "
                            "so no task is requested for the head the record names any more. The pending feedback is kept; when CI passes on the new "
                            "head `return_for_feedback` makes a task due again for it. A resume to this state requests no task in a tick that "
                            "observed another head than the recorded one, so this row records it first."),
            ("record_actionable_review", SELF): Transition(
                _O, None, ("authorized actionable review feedback",), _E(revision="bump", sets=("pending_feedback_evidence_ids",) + _PROCESSED_IDS),
                description="A review on the recorded head while a task is due, including one observed together with the CI failure that left the "
                            "submission gate or `development.waiting_ci`: it is recorded as pending feedback, so the task requested next carries it. "
                            "The CI evidence is kept."),
            # A published head on the branch that no development PR shows (a
            # human push before the first PR, or a head the record names
            # without one): its PR is opened before CI is awaited.
            ("open_development_pr", "development.waiting_ci"): _guarded(
                _OPEN_DEVELOPMENT_PR, TASK_TOTAL_REMAINS),
            ("refresh_planning", "queued.idle"): _REFRESH,
        }),
    "development.waiting_human": State(
        "human_wait", False, False,
        "A budget is exhausted (`failed_tasks`, `task_total`, `test_reruns`, or `github_failures`), the development PR does not match, CI on "
        "the head was interrupted repeatedly, the development PR could not be "
        "opened, or the worker asked a question; a human corrects the cause or answers and "
        "resumes.",
        transitions={
            ("resume_ci", "development.waiting_ci"): Transition(
                _C, RESUME,
                (EXACT_REVISION, pending_is("ci_interrupted", HEAD_CI_MISSING_ACTION),
                 DEVELOPMENT_PR_RECORDED),
                _RESUME_CI, description=_RESUME_CI_NOTE),
            ("resume_development", "development.fix_needed"): Transition(
                _C, RESUME,
                (EXACT_REVISION, pending_is_not("ci_interrupted", HEAD_CI_MISSING_ACTION)),
                _E(revision="bump", sets=("scope_grant",), clears=("pending_human_action",),
                  restarts=("task_total", "failed_tasks", "github_failures")),
                description="A fresh task is requested. After `answer_question` the task carries the human's "
                            "answer as steering, and after `repair_budget_exhausted` every "
                            "comment the human wrote on the tracking issue since. The pending "
                            "feedback is kept. " + _SCOPE_GRANT_NOTE + " " + _RESTART_NOTE),
            ("record_actionable_review", "development.fix_needed"): Transition(
                _O, None,
                ("authorized actionable review feedback",
                 pending_is("ci_interrupted", HEAD_CI_MISSING_ACTION),
                 DEVELOPMENT_PR_RECORDED),
                _E(revision="bump", sets=("pending_feedback_evidence_ids",) + _PROCESSED_IDS,
                   clears=("pending_human_action", FAILED_TASKS), restarts=("test_reruns",)),
                description="A review of the development PR on the recorded head ends the wait "
                            "for interrupted or missing CI by itself, the way a resume does: "
                            "the review is recorded as pending feedback, and the task requested "
                            "next answers it, so a reviewer who asks for a change to the CI "
                            "itself is heard without a separate `/upstreaming resume`. "
                            "`failed_tasks` starts again, as for a review recorded while CI is "
                            "awaited, and `test_reruns` starts again for the head. The CI "
                            "evidence is kept. A wait for any other pending action is not "
                            "observed, and a head that moved is read again after a resume."),
            ("refresh_planning", "queued.idle"): _REFRESH,
        }),
    "handoff.awaiting_submission": State(
        "gate", False, False, "Required CI passed on the exact head; a human may request upstream submission.",
        transitions={
            ("submit_upstream", "handoff.preparing"): Transition(
                _C, "/upstreaming submit-upstream", (EXACT_REVISION, "exact candidate head", NOT_PAUSED),
                _E(sets=("handoff_approval",), clears=("pending_human_action",)),
                description="The only submission command; it authorizes the submission rewrite and its review, and the whole deterministic handoff "
                            "preparation, which starts at the rewrite: no step of an earlier submission is recorded here. The development "
                            "branch and the development PR are never changed for the submission."),
            ("return_for_repair", "development.fix_needed"): Transition(
                _O, None, (CANDIDATE_FAILED,), _E(revision="bump", sets=("last_ci_evidence_id",), clears=_LEAVE_HANDOFF),
                description="Only a CI failure takes this row; the evidence of the failure is recorded. An actionable review without a failure takes "
                            "`record_actionable_review` at the gate; one observed with the failure is recorded by `record_actionable_review` in "
                            "`development.fix_needed`."),
            ("record_ci_cancelled", "development.fix_needed"): Transition(
                _O, None, (HEAD_CANCELLED, CANDIDATE_NOT_FAILED), _E(revision="bump", sets=("last_ci_evidence_id",), clears=_LEAVE_HANDOFF),
                description="CI can start again on the candidate head after its nomination, when the controller enables a workflow that the "
                            "series made safe. A job of that CI that no runner took would be read again by the tests of the submission, where a "
                            "rerun never passes, so the repair worker disables it on the fork first, as in `development.waiting_ci`. A review "
                            "observed with the cancel is recorded by `record_actionable_review` in `development.fix_needed`."),
            ("record_actionable_review", "development.fix_needed"): Transition(
                _O, None, ("authorized actionable review feedback", CANDIDATE_NOT_FAILED),
                _E(revision="bump", sets=("pending_feedback_evidence_ids",) + _PROCESSED_IDS, clears=_LEAVE_HANDOFF),
                description="The review is recorded as pending feedback, and the CI evidence of the candidate head is kept. When CI also failed on "
                            "the candidate head, `return_for_repair` applies instead, and the review is recorded in the same observation by "
                            "`record_actionable_review` in `development.fix_needed`."),
            ("record_head_change", "development.waiting_ci"): Transition(
                _O, None, ("the observed fork head differs from the candidate head",),
                _E(revision="bump", sets=("fork.head_sha", RERUNS), clears=("last_ci_evidence_id", "handoff_request", "pending_human_action"))),
            ("refresh_planning", "queued.idle"): _REFRESH,
        }),
    "handoff.preparing": State(
        "auto_wait", True, True,
        "Everything automatic between the submission command and the package: the rewrite task, the upstream branch, the tests on the clean head, "
        "and the submission comment. The record holds which step is done (`submission_rewrite_id`, `clean_head_sha`, "
        "`clean_head_ci_evidence_id`), and on each pass the controller does the first step that is not done. The upstream branch is the only "
        "branch written here, by the controller, never while an upstream PR is open from it; the development branch is not changed.",
        transitions={
            ("request_submission_rewrite", SELF): Transition(
                _K, None,
                (REWRITE_DUE, TASK_TOTAL_REMAINS, NOT_PAUSED,
                 UPSTREAM_BOUND),
                _E(task="allocate"), ("task_total",),
                "Step 1. The uncredentialed rewrite task reads the plan's contribution guidelines and "
                "the non-debug commits of the approved development series. It reshapes the "
                "commit messages (squashing only where the project's contributing "
                "instructions or reviewers require it, never splitting into trees the approved "
                "series does not have: a split the project requires returns the submission to "
                "development; the final tree is the same and no content the approved series "
                "does not have is added) and writes the upstream PR title and "
                "description after the project's pull request template and contributing "
                "instructions."),
            ("exhaust_task_total", "handoff.waiting_human"): Transition(
                _K, None, (REWRITE_DUE, TASK_TOTAL_EXHAUSTED),
                _E(sets=("pending_human_action=task_budget_exhausted", f"{PENDING_COUNTER}=task_total")),
                exhausts=("task_total",)),
            ("exhaust_failed_tasks", "handoff.waiting_human"): _in_step(REWRITE_REQUESTED, _EXHAUST_TASK_RECOVERY),
            ("allocate_task_retry", SELF): _in_step(REWRITE_REQUESTED, _ALLOCATE_TASK_RETRY),
            ("reallocate_after_pipeline_failure", SELF): _in_step(REWRITE_REQUESTED, _REALLOCATE_AFTER_PIPELINE_FAILURE),
            ("accept_submission_rewrite", SELF): Transition(
                _R, None, (REWRITE_REQUESTED, REWRITE_PASSED),
                _E(task="clear", sets=("submission_rewrite_id",), clears=(FAILED_TASKS,)),
                description="An accepted rewrite starts `failed_tasks` again. The trusted deterministic check before the Result is folded rebuilds the rewritten series on the frozen base and "
                            "requires the tree of the approved series without its debug commits, the upstream-facing validation of every commit, "
                            "attribution trailers of the App or of the approved commits, the plan's measurable commit rules, and every required "
                            "section of the pull request template in the description. The worker reviewed the series and text in its own run (the "
                            "review loop), and its report names no P0 finding left open. Nothing is posted. The rewrite evidence records the series, "
                            "title, description and the artifact that holds the series, which the build of the upstream branch writes. The report of "
                            "the task is stored as `worker_report` evidence. The accepted rewrite makes the upstream branch due."),
            ("reject_submission_rewrite", "development.fix_needed"): Transition(
                _R, None, (REWRITE_REQUESTED, REWRITE_FAILED),
                _E(revision="bump", task="clear", sets=("pending_feedback_evidence_ids",), clears=_LEAVE_HANDOFF),
                ("failed_tasks",),
                description="The task did not end in an accepted rewrite, so it counts in `failed_tasks`. The reasons are recorded as rewrite evidence and are the pending feedback of the next development task: a P0 finding "
                            "its review loop left open is one reason. Nothing is posted and the upstream branch is not written. The worker's report "
                            "is kept for the history of the later tasks."),
            ("confirm_clean_head", SELF): Transition(
                _K, None,
                (UPSTREAM_BRANCH_DUE, "the lease write and ref readback match the reviewed series, signed"),
                _E(sets=("clean_head_sha", "clean_head_ci_since", "clean_head_ci_dispatch",
                         RERUNS),
                   clears=(GITHUB_FAILURES,)),
                description="Step 2. The controller rebuilds the reviewed series from the artifact of "
                            "the rewrite and checks it with no credential, then reads the "
                            "upstream branch. A branch that already holds the rebuilt series "
                            "signed (one signed commit of the App for each reviewed commit, "
                            "with its tree and message) is recorded and nothing is written; "
                            "otherwise, with a token minted for the one fork, the controller "
                            "creates each reviewed commit again through the Git Data API of "
                            "the fork, which GitHub signs, pushes the signed head under an "
                            "exact-head lease, and reads the ref back. This row is taken only "
                            "when the ref read back is the signed head, which is the clean "
                            "head: the rebuilt head identifies the reviewed series, the signed "
                            "head is what the upstream PR must point at. When the clean head has another "
                            "tree than the candidate head, the controller dispatches the "
                            "project's required CI workflow on the upstream branch if it can be "
                            "dispatched, unless a run already exists for the head, and reads "
                            "the run back by head; the outcome is recorded as "
                            "`clean_head_ci_dispatch`. A failed call takes no row and is "
                            "counted in `github_failures`; the next pass reads again. The recorded "
                            "clean head makes its tests due."),
            ("require_branch_intervention", "handoff.waiting_human"): Transition(
                _K, None,
                (UPSTREAM_BRANCH_DUE,
                 ("a pull request is open from the upstream branch (upstream or in the fork), the development branch is "
                  "missing, or the record's development branch is not `riscv64-dev`")),
                _E(sets=("pending_human_action=upstream_branch_blocked",)),
                description="The upstream branch is left as it is and the reason is recorded: a human closes the pull request, restores the "
                            "development branch, or decides otherwise, then resumes."),
            ("expire_submission_rewrite", SELF): Transition(
                _K, None, (UPSTREAM_BRANCH_DUE, REWRITE_EXPIRED),
                _E(clears=("submission_rewrite_id",)),
                description="The series the upstream branch would be built from is no longer available. The accepted rewrite is cleared, which "
                            "makes the rewrite due again, also after a long human wait that resumed to this step."),
            ("accept_clean_head_ci", SELF): Transition(
                _O, None, (CLEAN_HEAD_TESTS_DUE, CLEAN_HEAD_CI_PASSED), _E(sets=("last_ci_evidence_id", "clean_head_ci_evidence_id")),
                description="Step 3. CI is a function of the tree: when the reviewed series has the tree of the candidate head (the approved "
                            "series had no debug commit), the CI evidence of the candidate head is CI on the clean head, and so it is when the clean head "
                            "differs from the candidate head only by workflow files its debug commits add or change (recorded by the build of the "
                            "upstream branch as `not_needed`). The recorded evidence makes the package due."),
            ("rerun_interrupted_ci", SELF): Transition(
                _RERUN_INTERRUPTED_CI.trigger, _RERUN_INTERRUPTED_CI.command, (CLEAN_HEAD_TESTS_DUE, *_RERUN_INTERRUPTED_CI.guard),
                _E(sets=("ci_rerun", "clean_head_ci_since")),
                charges=_RERUN_INTERRUPTED_CI.charges,
                description=_RERUN_INTERRUPTED_CI.description + " The bounded wait for CI on the clean head starts again, since CI was started "
                                                                "again."),
            ("exhaust_test_reruns", "handoff.waiting_human"): _in_step(CLEAN_HEAD_TESTS_DUE, _EXHAUST_TEST_RERUNS),
            ("require_clean_head_ci", "handoff.waiting_human"): Transition(
                _O, None, (CLEAN_HEAD_TESTS_DUE, CLEAN_HEAD_CI_MISSING), _E(sets=("pending_human_action=clean_head_ci_missing",)),
                description="The pending action names the missing CI on the clean head; a human runs it (or makes it runnable) and resumes, which "
                            "observes CI on the clean head again."),
            ("confirm_submission_package", "handoff.waiting_upstream_pr"): Transition(
                _K, None,
                (PACKAGE_DUE, "the package comment is read back"),
                _E(sets=("pending_human_action=open_upstream_pr", "handoff_request"),
                   clears=(GITHUB_FAILURES,)),
                description="Step 4. The controller reads the upstream branch and the comments of the "
                            "tracking issue. A comment that carries the marker of this package "
                            "(contribution, revision, clean head) is recorded and nothing is "
                            "posted; otherwise the controller posts the package (title, body, "
                            "prefilled compare link) and reads the "
                            "comment back. This row is taken only on that read-back, and "
                            "records the comment in `handoff_request`. A failed call takes no "
                            "row and is counted in `github_failures`; the next pass reads again, "
                            "so the package is never posted twice."),
            ("return_for_repair", "development.fix_needed"): Transition(
                _O, None, (REWRITE_ACCEPTED, SUBMISSION_NEEDS_REPAIR),
                _E(revision="bump", sets=("last_ci_evidence_id",), clears=_LEAVE_HANDOFF),
                description="Taken by whichever step finds it: the build of the upstream branch whose reviewed series does not rebuild or whose "
                            "lease conflicts, the tests of the clean head, or the package that finds the upstream branch moved, deleted, or "
                            "renamed. Nothing more is written to the upstream branch and no package is posted. A blocking CI failure records the "
                            "failing evidence of the clean head as `last_ci_evidence_id`, so the repair requested in `development.fix_needed` "
                            "names the failing job. Every other cause has no CI verdict: the recorded evidence of the "
                            "candidate head is kept."),
        }),
    "handoff.waiting_human": State(
        "human_wait", False, False,
        "A step of `handoff.preparing` failed repeatedly or needs a human: the submission rewrite task, writing the upstream branch (also while "
        "an upstream PR is open from it), CI on the clean head, or posting the submission package. A human corrects it and resumes. The resume "
        "returns to `handoff.preparing`, where the step to do again follows from what the record holds, and starts again the counter named in "
        "`pending_human_action.counter`. When the series itself must change (a clean head whose CI cannot run because a debug commit changed "
        "more than workflow files), `/upstreaming refresh` returns to complete planning instead, keeping the fork and the development PR.",
        transitions={
            ("resume_handoff", "handoff.preparing"): Transition(
                _C, RESUME, (EXACT_REVISION,),
                _E(revision="bump", sets=("clean_head_ci_since",), clears=("pending_human_action",),
                   restarts=("task_total", "failed_tasks", "github_failures", "test_reruns")),
                description="The one resume of the wait, whatever its pending action: the step that is not done is done again. After a failed "
                            "or exhausted rewrite task a fresh one is requested, which reviews its own series in its run; after a failed or "
                            "blocked upstream branch it is read and written again; after `ci_interrupted` or `clean_head_ci_missing` CI on the "
                            "clean head is observed again, its bounded wait starts again (`clean_head_ci_since`, set when a clean head is "
                            "recorded), and the first observation reruns interrupted jobs through `rerun_interrupted_ci`; after a failed "
                            "package comment it is read and posted again. " + _RESTART_NOTE),
            ("refresh_planning", "queued.idle"): Transition(
                _C, REFRESH,
                (EXACT_REVISION, NO_TASK, "development PR and head recorded", UPSTREAM_BRANCH_FREE),
                _REFRESH_EFFECTS,
                description="Returns to complete planning while keeping the fork and development PR, when the submission cannot go on "
                            "from the approved series: a clean head whose tree no CI ran on (a debug commit changed more than "
                            "workflow files), a rewrite that keeps failing. Everything the handoff recorded is cleared, the approval too, "
                            "and the upstream branch is left as it is; the next `submit_upstream` replaces it. No task is requested in "
                            "this wait (`exhaust_failed_tasks` clears the task it ends). The controller reads the open pull requests from the "
                            "upstream branch, in the upstream repository and in the fork, on every observation of this wait; the refresh "
                            "is refused while one is open, or when the read failed: a person may be submitting from it. Accepted while "
                            "paused."),
        }),
    "handoff.waiting_upstream_pr": State(
        "locked", False, False,
        "Waiting for a human to open the upstream PR from the package. Exactly three exits leave it: `verify_upstream_pr`, `retract_submission`, and "
        "`refresh_planning`; the rule `withdraw_deleted_issue` also ends it, like every non-terminal state.",
        transitions={
            ("record_audit_observation", SELF): Transition(
                _O, None, ("an observation that does not satisfy verify_upstream_pr",),
                description="Recorded for audit only; it never changes phase or activity."),
            ("verify_upstream_pr", "upstream_review.waiting_ci_or_review"): Transition(
                _O, None,
                (UPSTREAM_PR_ON_BASE, UPSTREAM_PR_FROM_BRANCH,
                 "a compatible human author"),
                # The base is kept, unless the upstream renamed the frozen base
                # before the PR was opened: GitHub redirects the recorded name to
                # the PR's base, that branch still contains `upstream.base_sha`,
                # and `upstream.base_ref` follows the new name (the guard
                # `UPSTREAM_PR_ON_BASE`). The entry of such an event is written in
                # plain words (`status_ledger.plain_message`).
                _E(sets=("upstream_pr", "upstream.base_ref"), clears=("pending_human_action",)),
                description="The head of the PR is recorded as it is read, whether or not it is the clean head: the branch may have been updated "
                            "from the base since the package was posted. A PR that is already merged is recorded too, and `record_merge` follows "
                            "on the next tick. The base branch is kept, unless the upstream renamed it before the PR was opened; then the "
                            "contribution follows the new name."),
            ("retract_submission", "development.fix_needed"): Transition(
                _C, "/upstreaming retract-pr",
                (EXACT_REVISION, "exact clean head"),
                _E(revision="bump", clears=(*_LEAVE_HANDOFF, "handoff_approval")),
                description="Stops reminders and unlocks branch work. The upstream branch is left as it is; the next `submit_upstream` replaces it, "
                            "starting at a fresh rewrite: the steps recorded for this submission are cleared."),
            ("refresh_planning", "queued.idle"): Transition(
                _C, REFRESH,
                (EXACT_REVISION, "exact clean head"),
                _REFRESH_EFFECTS,
                description="Returns to complete planning while keeping the fork. "
                            "Accepted while paused."),
        }),
    "upstream_review.waiting_ci_or_review": State(
        "auto_wait", False, False,
        "The upstream PR is open; upstream CI, review, and merge are observed. Only the upstream maintainers have something to do here: "
        "approve, comment, request changes, or merge; nobody using the porting agent has to act. Upstream CI is never rerun by the pipeline.",
        transitions={
            ("record_upstream_ci_failure", "upstream_review.fix_needed"): Transition(
                _O, None, ("an executed blocking failure on the upstream PR head", "not yet recorded for this head and CI run"),
                _E(sets=("last_ci_evidence_id",)),
                description="Fires once per head and CI run, so a failure that was already recorded does not request a revision again after a "
                            "resume. A failure is recorded when a failing job of it is not failing in the recorded evidence of the head, so a rerun "
                            "that fails again is recorded, and only record_head_change clears last_ci_evidence_id in upstream review."),
            ("record_actionable_review", "upstream_review.fix_needed"): Transition(
                _O, None, ("authorized actionable review feedback",),
                _E(revision="bump", sets=("pending_feedback_evidence_ids",) + _PROCESSED_IDS, clears=(FAILED_TASKS,)),
                description="The review is recorded as pending feedback, and `failed_tasks` starts again: the revision that follows answers "
                            "a review, not a failed test, whether or not upstream CI can be read on the head."),
            ("record_explanation", SELF): Transition(
                _O, None, ("authorized explanation-only inquiry",), _E(sets=_PROCESSED_IDS),
                description="Recorded and linked from the event log of the website; nothing is posted on the upstream PR. Revision and CI evidence "
                            "are kept."),
            ("record_head_change", "upstream_review.waiting_human"): Transition(
                _O, None, ("the upstream PR head changed and the pipeline did not publish the change",),
                _E(revision="bump", sets=("upstream_pr.head_sha", "pending_human_action=upstream_head_changed", RERUNS),
                   clears=("last_ci_evidence_id",))),
            ("record_pr_closed_unmerged", "upstream_review.waiting_human"): Transition(
                _O, None, ("the upstream PR is closed without merge",), _E(sets=("pending_human_action=pr_closed_unmerged",))),
            ("record_upstream_ci_pass", SELF): Transition(
                _O, None,
                ("every required CI job executed and passed on the upstream PR head", FAILED_TASKS_COUNTED),
                _E(clears=(FAILED_TASKS,)),
                description="Tests pass on the head of the upstream PR, so `failed_tasks` starts again: the revisions that later reviews ask "
                            "for are not counted with the tasks before it. Taken once, while the counter holds a count; the state, the "
                            "revision and the CI evidence are kept."),
            ("record_merge", "release_wait.idle"): Transition(
                _O, None,
                ("the upstream PR is merged",),
                _E(sets=("merge",))),
        }),
    "upstream_review.fix_needed": State(
        "auto_wait", True, True, "Upstream CI or actionable review needs a revision of the upstream PR head.",
        transitions={
            ("request_upstream_revision", "upstream_review.agent_running"): Transition(
                _K, None,
                ("the upstream PR head is the controlled fork ref", FAILING_JOB,
                 FAILED_TASKS_REMAINS, TASK_TOTAL_REMAINS, NOT_PAUSED,
                 UPSTREAM_BOUND),
                _E(task="allocate", sets=(TASK_FEEDBACK,)),
                ("task_total",),
                "A revision for the failing CI job recorded for the head." + _FEEDBACK_NOTE),
            ("request_review_revision", "upstream_review.agent_running"): Transition(
                _K, None,
                ("the upstream PR head is the controlled fork ref", NO_FAILING_JOB,
                 FAILED_TASKS_REMAINS, TASK_TOTAL_REMAINS, NOT_PAUSED, UPSTREAM_BOUND),
                _E(task="allocate", sets=(TASK_FEEDBACK,)), ("task_total",),
                "A revision driven only by review feedback." + _FEEDBACK_NOTE),
            ("exhaust_task_total", "upstream_review.waiting_human"): Transition(
                _K, None, (TASK_TOTAL_EXHAUSTED,), _E(sets=("pending_human_action=task_budget_exhausted", f"{PENDING_COUNTER}=task_total")),
                exhausts=("task_total",)),
            ("exhaust_failed_tasks", "upstream_review.waiting_human"): Transition(
                _K, None, (FAILED_TASKS_EXHAUSTED, TASK_TOTAL_REMAINS),
                _E(sets=("pending_human_action=repair_budget_exhausted", f"{PENDING_COUNTER}=failed_tasks")),
                description="As many revision tasks in a row as `failed_tasks` allows ended without a head whose tests pass. The resume starts "
                            "the counter again.",
                exhausts=("failed_tasks",)),
        }),
    "upstream_review.agent_running": State(
        "running", False, True,
        "A revision task for the upstream PR head is requested or running, or its Result is being verified. The worker run pushes the revision to "
        "`riscv64`, the branch of the upstream PR.",
        transitions={
            ("record_pushed_revision", "upstream_review.waiting_ci_or_review"): Transition(
                _R, None, (REVISION_PUSHED,),
                _E(revision="bump", task="clear", sets=("upstream_pr.head_sha",), clears=(CARRIED_FEEDBACK,)), ("failed_tasks",),
                description=_PUSHED_NOTE + "The pushed revision answers exactly the feedback its task carried. `upstream_pr.head_sha` records the head the "
                            "controller read on the upstream branch, which is the head the Result names. The report of the task is stored as "
                            "`worker_report` evidence."),
            ("reject_pushed_revision", "upstream_review.fix_needed"): Transition(
                _R, None, (REVISION_PUSHED_REJECTED,), _E(revision="bump", task="clear", sets=("upstream_pr.head_sha",)),
                ("failed_tasks",),
                "The revision is on the upstream branch, at the head the Result names, but a check made after the push failed (the review loop, the "
                "riscv64 reproduction, the commit rules, the delivered series, or the admitted scope), or did not run (the push job reports a failed "
                "push that the controller finds on the branch). The pushed head is recorded, so it is not an external change, and the next revision "
                "starts from it. The pending feedback is kept, and the stage and reason of the check are stored with the report as `worker_report` "
                "evidence; a report that is missing or invalid never keeps the row from being taken."),
            ("replan_revision", "upstream_review.fix_needed"): Transition(
                _R, None, (REVISION_BRANCH_MOVED,), _E(revision="bump", task="clear", sets=("upstream_pr.head_sha",)),
                description="The upstream branch moved while the revision task was due or running, to a head no Result recorded: ahead of the "
                            "recorded head, rewritten, or on another line (the push of an earlier run whose Result was lost, or a push from outside "
                            "the pipeline). No state of upstream review observes the branch while a task is due or running, so the fold of the stale "
                            "Result records the head the controller reads and the next revision task starts again from it. It charges nothing, since "
                            "the task did not cause the move; each task it leads to still charges `task_total`. The pending feedback is kept, and "
                            "the worker's report and patch are kept for the history of the later tasks."),
            ("reject_patch_proposal", "upstream_review.fix_needed"): Transition(
                _R, None, ("the proposal is rejected for the current revision, or the worker reports it is blocked",),
                _E(revision="bump", task="clear"), ("failed_tasks",),
                "The pending feedback is kept. The worker's report and patch are kept for the history of the later tasks. A Result that pushed "
                "nothing is rejected here, as is one whose push the controller does not find on the upstream branch while the branch is at the "
                "recorded head."),
            ("require_reviewer_answer", "upstream_review.waiting_human"): Transition(
                _R, None, ("the worker reports that no change is needed",), _E(task="clear", sets=("pending_human_action=answer_reviewer",)),
                description="The worker found that no change is needed: a human answers the reviewer, or, when the task answered an upstream CI "
                            "failure, judges that failure (the pipeline never reruns upstream CI) and resumes. The failure stays recorded, so the "
                            "resume requests no revision for it, and a rerun that fails again is recorded anew. The pipeline posts nothing on the "
                            "upstream PR. The report of the task is stored as `worker_report` evidence."),
            ("require_clarification", "upstream_review.waiting_human"): Transition(
                _R, None, (CLARIFICATION_NEEDED,), _E(task="clear", sets=("pending_human_action=answer_question",)), description=_CLARIFICATION_NOTE),
            ("exhaust_failed_tasks", "upstream_review.waiting_human"): _EXHAUST_TASK_RECOVERY,
            ("allocate_task_retry", SELF): _ALLOCATE_TASK_RETRY,
            ("reallocate_after_pipeline_failure", SELF): _REALLOCATE_AFTER_PIPELINE_FAILURE,
        }),
    "upstream_review.waiting_human": State(
        "human_wait", False, False,
        "The upstream PR was closed unmerged, its head changed, a reviewer needs an answer, the worker asked a question, or recovery or a budget is "
        "exhausted; someone using the porting agent triages it, since the pipeline cannot make progress on its own.",
        transitions={
            ("resume_upstream_review", "upstream_review.waiting_ci_or_review"): Transition(
                _C, RESUME,
                (EXACT_REVISION, pending_is("pr_closed_unmerged", "answer_reviewer", "upstream_head_changed"),
                 PR_OPEN_AGAIN),
                _E(revision="bump", clears=("pending_human_action", "pending_feedback_evidence_ids")),
                description="No revision task is requested. The pending feedback is cleared: after `answer_reviewer` a human answered it, and this "
                            "is the one resume that clears feedback; the other two pending actions are entered from `upstream_review.waiting_ci_or_review`, "
                            "which holds none. A PR merged during the wait is recorded by `record_merge` from the wait itself, before any "
                            "resume."),
            ("resume_upstream_revision", "upstream_review.fix_needed"): Transition(
                _C, RESUME,
                (EXACT_REVISION,
                 pending_is("task_failed", "repair_budget_exhausted", "task_budget_exhausted", "answer_question", BASE_BRANCH_UNAVAILABLE,
                            UPSTREAM_UNAVAILABLE)),
                _E(revision="bump", sets=("scope_grant",), clears=("pending_human_action",),
                   restarts=("task_total", "failed_tasks", "github_failures")),
                description="Only when a revision task failed (its run, or a budget) or the worker asked a question (`answer_question`): the next "
                            "revision task carries the answer as steering. The pending feedback is kept. " + _SCOPE_GRANT_NOTE + " "
                            + _RESTART_NOTE),
            ("record_merge", "release_wait.idle"): Transition(
                _O, None,
                ("the upstream PR is merged",),
                _E(sets=("merge",), clears=("pending_human_action",)),
                description="The upstream maintainers merged the PR while it waited for a human: whatever the wait was for (a reviewer to "
                            "answer, a question, a budget, a changed head, a closed PR reopened), the merge settles it. The pending action "
                            "is cleared and the official release is observed; pending feedback is kept in the record, and no task "
                            "answers it. The upstream PR is read on every "
                            "tick of this wait."),
        }),
    TRACKING: State(
        "auto_wait", False, False,
        "An upstream PR that `/upstreaming track` named, in upstream review or after a park, is tracked for accounting only. Its head is not "
        "the upstream branch of the contribution fork, the one branch the pipeline writes, so the pipeline never writes it: no task is requested, and its reviews, "
        "its CI and its head are not acted on. Only its merge and its closure are observed; nobody using the porting agent has to act.",
        transitions={
            ("record_merge", "release_wait.idle"): Transition(
                _O, None,
                ("the upstream PR is merged",),
                _E(sets=("merge",)),
                description="The tracked PR is merged: the official release is observed, as for a PR the pipeline prepared."),
            ("record_pr_closed_unmerged", TRACKING_WAIT): Transition(
                _O, None, ("the upstream PR is closed without merge",), _E(sets=("pending_human_action=pr_closed_unmerged",)),
                description="A human reads why, and tracks another PR, resumes once this one is open again, or stops."),
        }),
    TRACKING_WAIT: State(
        "human_wait", False, False,
        "The tracked upstream PR was closed without a merge; someone using the porting agent decides what follows: track another PR (the PR "
        "of the contribution fork returns to upstream review), resume once this one is open again, park, or abandon.",
        transitions={
            ("resume_tracking", TRACKING): Transition(
                _C, RESUME,
                (EXACT_REVISION, PR_OPEN_AGAIN),
                _E(revision="bump", clears=("pending_human_action",)),
                description="The tracked PR is observed open again: it is tracked again, for accounting only. A PR that is still closed "
                            "refuses the resume; `/upstreaming track` names another PR from the wait."),
            ("record_merge", "release_wait.idle"): Transition(
                _O, None,
                ("the upstream PR is merged",),
                _E(sets=("merge",), clears=("pending_human_action",)),
                description="The tracked PR was opened again and merged during the wait: the merge settles it, and the official release is "
                            "observed. The tracked PR is read on every tick of this wait."),
        }),
    "release_wait.idle": State(
        "auto_wait", False, False,
        "The upstream PR is merged; the official release is observed: PyPI coverage of a recorded target contract, else the first PyPI release of "
        "the distributions or the first GitHub release of the upstream repository after the merge that has a linux riscv64 wheel or asset.",
        transitions={
            ("record_release_incomplete", SELF): Transition(_O, None, ("release evidence does not yet satisfy the acceptance contract",)),
            ("require_release_intervention", "release_wait.waiting_human"): Transition(
                _O, None, ("release evidence needs operator action",), _E(sets=("pending_human_action",))),
            ("verify_release", "released.idle"): Transition(
                _O, None, ("verified release coverage satisfies the acceptance contract",), _E(sets=("release_acceptance",), clears=_FLAG_FIELDS)),
        }),
    "release_wait.waiting_human": State(
        "human_wait", False, False, "Release evidence needs operator action.",
        transitions={
            ("resume_release_observation", "release_wait.idle"): Transition(_C, RESUME, (EXACT_REVISION,), _RESUME_EFFECTS),
        }),
    "released.idle": State("terminal", False, False, "Verified official release coverage satisfies the acceptance contract."),
    "parked.idle": State(
        "generation_end", False, False,
        "The generation ended without success; a clean restart is possible. An upstream PR that carries the change another way is tracked "
        "from here by `/upstreaming track`.",
        transitions={
            ("restart_generation", "queued.idle"): Transition(
                _C, REFRESH,
                (EXACT_REVISION, "no open upstream PR"),
                _E(revision="bump", generation="bump", task="clear",
                   sets=("admission_override", "upstream.base_ref")),
                description="Starts a clean generation that runs complete planning; "
                            "identity, events, evidence, and replay fences are kept. An optional "
                            "class and paths, given together, are stored with the reason as "
                            "`admission_override`; a refresh that names only one of them is "
                            "refused and changes nothing. "
                            "`upstream.base_ref` is the optional `branch` of the command, else "
                            "the target branch the request asked for at intake, else none (the "
                            "upstream default branch is bound). A recorded upstream PR whose head is "
                            "not the upstream branch of the contribution fork, one that was tracked "
                            "for accounting only, never refuses the restart: the pipeline does not "
                            "write it. Accepted while paused."),
        }),
    "closed.idle": State(
        "terminal", False, False, "No further work: withdrawn, not applicable, already satisfied, or abandoned. The reason is `terminal_reason`."),
}

# Transitions that apply in many states, keyed by verb.
# --------------------------------------------------------------------------
# State invariants
#
# Each state names the invariants every record in it satisfies
# (``State.requires``). An invariant is a pure predicate of the record, with
# what makes it true and false: the guards that imply it (``IMPLIES``), the
# effect entries that establish it, the effect entries that destroy it, and
# the existing verbs that heal a loaded record that violates it. ``lifecycle
# check`` proves that no row enters a state without its requirements: for
# every row and every requirement of its target, the requirement held in the
# source and the effects keep it, a guard of the row implies it, or the
# effects establish it (``_check_state_requirements``). The engine refuses a
# row from a record that violates the requirements of its state
# (``source_invalid``) and a row whose record after it violates those of its
# target (``target_invalid``); a loaded record that violates one is healed
# by the invariant's rows, never edited by hand.


@dataclass(frozen=True)
class Invariant:
    """``check(record)`` is ``None`` when the invariant holds and why not
    otherwise. ``establish``/``destroy`` decide from a row's effects (and the
    flag verb) whether the row makes it true or false; ``heal`` are the
    verbs a record violating it may still take (``exempt_from_requirements``),
    the last of which is the one a loaded record takes when the controller
    plans nothing that establishes it (empty: the controller's stop after a
    processing error)."""

    description: str
    check: Callable[[dict], str | None]
    establish: Callable[[Transition, str], bool]
    destroy: Callable[[Transition, str], bool]
    heal: tuple[str, ...] = ()


def _sets(t: Transition) -> set[str]:
    return {_field_name(entry) for entry in t.effects.sets}


def _clears(t: Transition) -> set[str]:
    return {_field_name(entry) for entry in t.effects.clears}


def _bumps(t: Transition) -> bool:
    return t.effects.generation == "bump"


def _present(name: str, why: str) -> Callable[[dict], str | None]:
    def check(record: dict) -> str | None:
        node: Any = record
        for part in name.split("."):
            node = node.get(part) if isinstance(node, dict) else None
        return None if node else why
    return check


def _absent(name: str, why: str) -> Callable[[dict], str | None]:
    present = _present(name, "")

    def check(record: dict) -> str | None:
        return why if present(record) is None else None
    return check


def _plan(record: dict) -> str | None:
    if record.get("plan_evidence_id") and record.get("scope_paths"):
        return None
    return "no verified plan and admitted scope (`plan_evidence_id`, `scope_paths`) are recorded"


def _bound(record: dict) -> str | None:
    upstream = record.get("upstream") or {}
    if all(upstream.get(k) is not None for k in ("repository_id", "base_ref", "base_sha")):
        return None
    return "the upstream identity and base are not bound"


def _fork(record: dict) -> str | None:
    fork = record.get("fork") or {}
    return None if fork.get("repository_id") and fork.get("name") else "no fork is recorded"


def dev_pr_problem(record: dict) -> str | None:
    """Why the record names no development PR and head, or ``None``: what
    is missing, the PR, the head, or both."""
    fork = record.get("fork") or {}
    if fork.get("pr_number") and fork.get("head_sha"):
        return None
    if fork.get("head_sha"):
        return "no development PR is recorded"
    if fork.get("pr_number"):
        return "no development head is recorded"
    return "no development PR and head are recorded"


_dev_pr = dev_pr_problem


def _candidate(record: dict) -> str | None:
    head = (record.get("fork") or {}).get("head_sha")
    if head and (record.get("handoff_request") or {}).get("head") == head:
        return None
    return "no candidate head is recorded for the recorded fork head"


def _not_paused(record: dict) -> str | None:
    return "the contribution is paused" if record.get("paused") else None


def _row_sets_task(t: Transition) -> bool:
    return t.effects.task in ("allocate", "reallocate")


def _row_clears_task(t: Transition) -> bool:
    return t.effects.task == "clear" or _bumps(t)


INVARIANTS: dict[str, Invariant] = {
    "bound": Invariant(
        "the upstream identity and base are bound", _bound, lambda t, verb: bool(_sets(t) & {"upstream.repository_id", "upstream.base_sha"}),
        lambda t, verb: _bumps(t)),
    "plan": Invariant(
        "a verified plan and its admitted scope are recorded", _plan, lambda t, verb: {"plan_evidence_id", "scope_paths"} <= _sets(t), lambda t,
        verb: _bumps(t) or bool(_clears(t) & {"plan_evidence_id", "scope_paths"})),
    "fork": Invariant("the fork is recorded", _fork, lambda t, verb: "fork" in _sets(t), lambda t, verb: _bumps(t) or "fork" in _clears(t)),
    "dev_pr": Invariant(
        "a development PR and its head are recorded", _dev_pr,
        lambda t, verb: "fork.pr_number" in _sets(t),
        lambda t, verb: _bumps(t) or bool(_clears(t) & {"fork", "fork.pr_number"})
        or "fork" in _sets(t),
        heal=("open_development_pr", "exhaust_github_failures", "record_pr_mismatch")),
    "task": Invariant(
        "A task is requested", _present("active_task", "no task is requested"), lambda t, verb: _row_sets_task(t), lambda t,
        verb: _row_clears_task(t)),
    "pending": Invariant(
        "a pending human action is recorded", _present("pending_human_action", "no pending human action is recorded"), lambda t,
        verb: "pending_human_action" in _sets(t), lambda t,
        verb: _bumps(t) or ("pending_human_action" in _clears(t) and "pending_human_action" not in _sets(t))),
    "no_pending": Invariant(
        "no pending human action is recorded", _absent("pending_human_action", "a pending human action is recorded"), lambda t,
        verb: _bumps(t) or ("pending_human_action" in _clears(t) and "pending_human_action" not in _sets(t)), lambda t,
        verb: "pending_human_action" in _sets(t)),
    "candidate": Invariant(
        "the candidate head of the submission is the recorded fork head", _candidate, lambda t, verb: "handoff_request" in _sets(t), lambda t,
        verb: _bumps(t) or "handoff_request" in _clears(t) or "fork.head_sha" in _sets(t)),
    "upstream_pr": Invariant(
        "the upstream PR is recorded", _present("upstream_pr", "no upstream PR is recorded"), lambda t, verb: "upstream_pr" in _sets(t), lambda t,
        verb: _bumps(t) or "upstream_pr" in _clears(t)),
    "merge": Invariant(
        "the merge of the upstream PR is recorded", _present("merge", "no merge is recorded"), lambda t, verb: "merge" in _sets(t), lambda t,
        verb: _bumps(t) or "merge" in _clears(t)),
    "parked_reason": Invariant(
        "the reason of the park is recorded", _present("parked_reason", "no reason of the park is recorded"), lambda t,
        verb: "parked_reason" in _sets(t), lambda t, verb: _bumps(t) or "parked_reason" in _clears(t)),
    "not_paused": Invariant(
        "the contribution is not paused", _not_paused, lambda t, verb: "paused" in _clears(t) or verb in FLAGS["paused"].cleared_by, lambda t,
        verb: verb in FLAGS["paused"].set_by),
}

# The guards that imply an invariant: when the guard holds on the source
# record, the invariant holds on it.
IMPLIES: dict[str, tuple[str, ...]] = {
    UPSTREAM_BOUND: ("bound",),
    REVIEW_HOLDINGS: ("bound", "plan", "fork"),
    NOT_PAUSED: ("not_paused",),
    "development PR and head recorded": ("dev_pr",),
}


RULES: dict[str, Rule] = {
    "park_contribution": Rule(
        "parked.idle",
        Transition(
            _C, PARK,
            (ANY_REVISION,),
            _E(task="clear", sets=("parked_reason", "previous_phase")),
            description="Ends the current generation; evidence is kept for audit. `parked_reason` "
                        "is the reason of the command, or a fixed text when it gives none. "
                        "Accepted while paused."),
        "every non-terminal state except `parked.idle`, `handoff.waiting_upstream_pr`, "
        "`release_wait.*`, and `upstream_review.*` other than `upstream_review.waiting_human`",
        kinds=("auto_wait", "running", "human_wait", "gate", "locked"),
        exclude=("handoff.waiting_upstream_pr", "release_wait.*", "upstream_review.*"), include=("upstream_review.waiting_human",)),
    "abandon": Rule(
        "closed.idle",
        Transition(
            _C, ABANDON,
            (ANY_REVISION,),
            _E(task="clear", sets=("terminal_reason=abandoned",), clears=_FLAG_FIELDS),
            description="Ends the contribution in one step, without a park first: for a change "
                        "that is no longer needed, such as one whose support the upstream merged "
                        "another way. `terminal_reason` is `abandoned`; the reason the human "
                        "gave, if any, is kept in the event only. The requested task and the "
                        "held Result are cleared; a run of the cleared task that still delivers "
                        "a Result is recorded as a late effect. The fork and the development PR "
                        "are left as they are. Accepted while paused; it ends the pause."),
        "every state in which `park_contribution` applies, and `parked.idle`",
        kinds=("auto_wait", "running", "human_wait", "gate", "locked", "generation_end"),
        exclude=("handoff.waiting_upstream_pr", "release_wait.*", "upstream_review.*"), include=("upstream_review.waiting_human",)),
    "track_upstream_pr": Rule(
        TRACKING,
        Transition(
            _C, TRACK,
            (ANY_REVISION, TRACKED_PULL_READ, TRACKED_PULL_ELSEWHERE),
            _E(task="clear", sets=("upstream_pr",), clears=("pending_human_action", "parked_reason", "previous_phase")),
            description="Records the pull request the command names (`pr=`, a number or a URL of the upstream repository) as the upstream "
                        "PR of the contribution, in place of the one recorded if any, for accounting only: the change reaches the "
                        "upstream through a PR the pipeline cannot work on, since its head is not the upstream branch of the "
                        "contribution fork. `upstream_pr.registered_by` is the author of the command. The requested task and the held "
                        "Result are cleared; a run of the cleared task that still delivers a Result is recorded as a late effect. The "
                        "pending human action and the reason of a park are cleared; everything else the record holds (the plan, the "
                        "fork, the development PR, the upstream branch, the pending feedback, the evidence) is kept as it is, and "
                        "nothing is written to the fork or to the PR. From `parked.idle` the generation is kept: no planning runs. A PR "
                        "closed without a merge is refused. Accepted while paused; the pause is kept."),
        "every state of `upstream_review` and of `upstream_tracking`, and `parked.idle`",
        states=TRACK_STATES),
    "track_fork_pr": Rule(
        "upstream_review.waiting_ci_or_review",
        Transition(
            _C, TRACK,
            (ANY_REVISION, TRACKED_PULL_READ, TRACKED_PULL_ON_FORK, REVIEW_HOLDINGS),
            _E(revision="bump", task="clear", sets=("upstream_pr",),
               clears=("pending_human_action", "last_ci_evidence_id", "parked_reason", "previous_phase")),
            description="The pull request the command names is from the upstream branch of the contribution fork, the branch the pipeline "
                        "writes, against the base branch of the contribution: it becomes the upstream PR, in place of the one recorded if "
                        "any, and the contribution follows it as it follows the PR a human opened from the package. Its CI, its "
                        "reviews, its head, its merge and its closure are observed, and a revision task answers them. "
                        "`upstream_pr.head_sha` is the head the controller read, and the CI evidence of the head recorded before is "
                        "cleared, so CI is read again for this PR. The requested task and the held Result are cleared, and the revision "
                        "is bumped, so a run of the cleared task that still delivers a Result is recorded as a late effect. The pending "
                        "human action and the reason of a park are cleared; the pending feedback is kept, and the next revision task "
                        "carries it. From `parked.idle` the generation and its budgets are kept: the review continues where the park "
                        "left it, and no planning runs. A record that lacks the bound upstream, the plan or the fork (one parked before "
                        "development) cannot be worked on: its PR is tracked for accounting only. A PR closed without a merge is "
                        "refused. Accepted while paused; the pause is kept."),
        "every state of `upstream_review` and of `upstream_tracking`, and `parked.idle`",
        states=TRACK_STATES),
    "record_reminder": Rule(
        SELF,
        Transition(
            _K, None, ("at least `human_sla_business_days.reminder` business days since the request or the last reminder", NOT_PAUSED),
            _E(sets=("pending_human_action.reminded_at",)),
            description="Posts an append-only reminder of the pending human step. In `handoff.waiting_upstream_pr` the reminder text carries the "
                        "package link and the exact head, and states when an observed PR does not match. Days are whole days from the exact time of "
                        "the request or of the last reminder; a day counts when it ends on a weekday (UTC). A reminder that came due during a pause "
                        "is posted after the resume, in the same tick."),
        "every state of kind `gate`, `human_wait`, or `locked`", kinds=REMINDER_KINDS),
    "record_source_unavailable": Rule(
        SELF,
        Transition(
            _O, None, (BASE_BRANCH_UNREAD, GITHUB_FAILURES_REMAINS, NOT_PAUSED),
            charges=("github_failures",),
            description="A network error, a server error, a rate limit, or a repository that "
                        "cannot be read: the contribution stays, and a later tick reads the "
                        "upstream again. A failed read is charged only when it is the first of "
                        "a run, or when it falls in a later spacing slot than the last charged "
                        "read (slots of `retries.source_unavailable_minutes` divided by "
                        "`retries.github_failures`, counted from the first counted "
                        "failure, so that a tick a little early or late still counts); a failed "
                        "read in the same slot writes nothing, so a burst of ticks adds no "
                        "events, and a read after a long pause counts once. A tick that reads "
                        "the upstream starts `github_failures` again, unless it counts a "
                        "failed call of the step."),
        "every state in which the controller needs the upstream base branch: "
        "`queued.idle`, `queued.provisioning`, `planning.idle`, `development.fix_needed`, "
        "and `upstream_review.fix_needed`; `handoff.preparing` has the same row of its own, "
        "guarded by the step in which the rewrite task is due",
        states=("queued.idle", "queued.provisioning", "planning.idle", "development.fix_needed",
                "upstream_review.fix_needed")),
    "withdraw_deleted_issue": Rule(
        "closed.idle",
        Transition(
            _O, None,
            ("the tracking issue is deleted",),
            _E(task="clear", sets=("terminal_reason=withdrawn",),
               clears=_FLAG_FIELDS),
            description="The controller read the tracking issue directly and GitHub answered "
                        "404 or 410: a failed read of its comments alone never takes this row. "
                        "`terminal_reason` is `withdrawn`. The requested task and the held "
                        "Result are cleared; a run of "
                        "the cleared task that still delivers a Result is recorded as a late "
                        "effect. Nothing is "
                        "posted on the deleted issue and no label is set. "
                        "The fork and the development PR are left as they are."),
        "every state that is not terminal, so that a deleted tracking issue ends the "
        "contribution wherever it is",
        exclude=("closed.*", "released.*")),
    "record_late_effect": Rule(
        SELF,
        Transition(
            _R, None, ("the Result does not match the current generation, revision, and a requested task",),
            description="Recorded in the events for audit. The Result is never folded, the publisher refuses it, and the state never changes."),
        "every state"),
}


def rule_states(verb: str) -> tuple[str, ...]:
    """The states a rule applies in, in table order."""
    from fnmatch import fnmatchcase

    rule = RULES[verb]

    def matches(key: str, patterns: tuple[str, ...]) -> bool:
        return any(fnmatchcase(key, p) for p in patterns)

    return tuple(
        key for key, state in LIFECYCLE.items()
        if (not rule.kinds or state.kind in rule.kinds)
        and (not rule.states or matches(key, rule.states))
        and (not matches(key, rule.exclude) or matches(key, rule.include)))


def expand_rules() -> None:
    """Add one row per matching state for every rule, after the state's own rows."""
    for verb, rule in RULES.items():
        for key in rule_states(verb):
            transitions = LIFECYCLE[key].transitions
            if any(v == verb for v, _to in transitions):
                raise ValueError(f"{key} already has a transition {verb}")
            transitions[(verb, SELF if rule.target == key else rule.target)] = rule.transition


# The states in which the controller needs the upstream base branch (a task or
# the fork provisioning is due), each with the human wait it leads to when
# the base branch is unavailable: the wait of its phase, and for a request
# before planning, the wait of its phase, whose resume returns to
# `queued.idle`. `handoff.preparing` needs the base branch only while its
# rewrite task is due: its rows carry that step guard (`REWRITE_DUE`).
BASE_BRANCH_WAITS = {
    "queued.idle": "queued.waiting_human",
    "queued.provisioning": "queued.waiting_human",
    "planning.idle": "planning.waiting_human",
    "development.fix_needed": "development.waiting_human",
    SUBMISSION_PREPARING: "handoff.waiting_human",
    "upstream_review.fix_needed": "upstream_review.waiting_human",
}


def needs_base_branch(record: dict) -> bool:
    """Whether the controller needs the upstream base branch for ``record``
    now: a task or the fork provisioning is due (``BASE_BRANCH_WAITS``)."""
    state = f"{record.get('phase')}.{record.get('activity')}"
    if state == SUBMISSION_PREPARING:
        return submission_step(record) == STEP_REWRITE and not record.get("active_task")
    return state in BASE_BRANCH_WAITS



# The failed calls that `exhaust_github_failures` also ends in a state that
# reads the upstream, by the pending action of each.
STEP_FAILURES = {
    "queued.provisioning": (PROVISIONING_EXHAUSTED,),
    "development.fix_needed": (DEVELOPMENT_PR_NOT_OPENED,),
    SUBMISSION_PREPARING: ("upstream_branch_failed", "submission_comment_failed"),
}
STEP_FAILURE_NOTES = {
    "development.fix_needed": " The calls that open the development PR of a head on the branch that no PR shows end here only while "
                              "`task_total` remains: its exhaustion takes `exhaust_task_total` first.",
}
_UNAVAILABLE_NOTE = "While the contribution waits, the upstream is read again only once an authorized resume is posted."
_REQUIRE_BASE_BRANCH = Transition(
    _O, None, (BASE_BRANCH_GONE, NOT_PAUSED),
    _E(sets=(f"pending_human_action={BASE_BRANCH_UNAVAILABLE}",)),
    description="Records whether the branch does not exist or was renamed, and to which name. "
                + _UNAVAILABLE_NOTE + " Once the branch exists again, a resume continues; to "
                "continue on another branch, the contribution is parked first and then restarted "
                "on that branch.")
for _state, _wait in BASE_BRANCH_WAITS.items():
    LIFECYCLE[_state].transitions[("require_base_branch", _wait)] = \
        _in_step(REWRITE_DUE, _REQUIRE_BASE_BRANCH) if _state == SUBMISSION_PREPARING \
        else _REQUIRE_BASE_BRANCH
    # One row for the failed reads and the failed calls of the state: in
    # `handoff.preparing` the step that is due decides which can fail.
    LIFECYCLE[_state].transitions[("exhaust_github_failures", _wait)] = _exhaust_github_failures(
        BASE_BRANCH_UNAVAILABLE, UPSTREAM_UNAVAILABLE, *STEP_FAILURES.get(_state, ()),
        note=STEP_FAILURE_NOTES.get(_state, ""))
# The failed read within `github_failures`, where the rewrite task is due: the
# row of the rule `record_source_unavailable`, guarded by its step.
LIFECYCLE[SUBMISSION_PREPARING].transitions[("record_source_unavailable", SELF)] = _in_step(
    REWRITE_DUE, RULES["record_source_unavailable"].transition)

# The wait that failed reads caused ends once the upstream is read again: the
# same transition as the resume a human would post, taken by the controller.
# Each wait returns to the state its posted resume returns to.
UPSTREAM_READ_RESUMES = {
    "planning.waiting_human": "planning.idle",
    "queued.waiting_human": "queued.idle",
    "development.waiting_human": "development.fix_needed",
    "handoff.waiting_human": SUBMISSION_PREPARING,
    "upstream_review.waiting_human": "upstream_review.fix_needed",
}
_RESUME_UPSTREAM_READ_DESCRIPTION = (
    "Ends a wait that failed reads caused once a tick reads the upstream again with its recorded id: the step that was due runs again, and the "
    "tracking issue states that the contribution continues. A wait the upstream's own answer caused (a missing or renamed branch) still needs a resume.")


def _resume_upstream_read(*restarts: str) -> Transition:
    # A tick row: the wait has no observation row, so
    # the head and CI are not observed while it lasts. It ends the wait that
    # failed reads caused (the counter `github_failures`).
    return Transition(
        _K, None,
        (pending_is(BASE_BRANCH_UNAVAILABLE, UPSTREAM_UNAVAILABLE), UPSTREAM_READ_WAIT,
         UPSTREAM_READ_AGAIN, NOT_PAUSED),
        _E(revision="bump", clears=("pending_human_action",), restarts=restarts),
        description=_RESUME_UPSTREAM_READ_DESCRIPTION)


for _wait, _to in UPSTREAM_READ_RESUMES.items():
    _row = _resume_upstream_read("github_failures")
    LIFECYCLE[_wait].transitions[("resume_upstream_read", _to)] = _row

# A renamed base branch of an open upstream PR: the record follows the
# rename, in the states of upstream review that read the base branch, and
# ends the wait the rename caused. A paused record follows it once resumed.
_FOLLOW_RENAMED_BASE = Transition(
    _O, None, (BASE_RENAMED_IN_PR, NOT_PAUSED),
    _E(sets=("upstream.base_ref", "upstream_pr.base_ref")),
    description="`upstream.base_ref` and the recorded base of the upstream PR become the new "
                "name; `upstream.base_sha` is kept, since the renamed branch still contains it. "
                "The tracking issue states the rename.")
for _state in ("upstream_review.waiting_ci_or_review", "upstream_review.fix_needed"):
    LIFECYCLE[_state].transitions[("follow_renamed_base", SELF)] = _FOLLOW_RENAMED_BASE
LIFECYCLE["upstream_review.waiting_human"].transitions[
    ("resume_renamed_base", "upstream_review.fix_needed")] = Transition(
    _O, None, (pending_is(BASE_BRANCH_UNAVAILABLE), BASE_RENAMED_IN_PR, NOT_PAUSED),
    _E(revision="bump", sets=("upstream.base_ref", "upstream_pr.base_ref"),
       clears=("pending_human_action",), restarts=("github_failures",)),
    description="The wait a renamed base branch caused ends without a human: the record follows "
                "the rename as `follow_renamed_base` does, and the revision task that was due "
                "is due again. The tracking issue states the rename.")

expand_rules()

# The invariants of each state (``INVARIANTS``).
_DEV = ("bound", "plan", "fork")
_HANDOFF = (*_DEV, "dev_pr")
REQUIRES: dict[str, tuple[str, ...]] = {
    "queued.idle": ("no_pending",),
    "planning.idle": ("fork", "no_pending"),
    "planning.agent_running": ("bound", "fork", "task", "no_pending", "not_paused"),
    "planning.waiting_human": ("fork", "pending"),
    "queued.provisioning": ("bound", "no_pending"),
    "queued.waiting_human": ("pending",),
    "development.fix_needed": (*_DEV, "no_pending"),
    "development.agent_running": (*_DEV, "task", "no_pending", "not_paused"),
    "development.waiting_ci": (*_DEV, "dev_pr", "no_pending"),
    "development.waiting_human": (*_DEV, "pending"),
    "handoff.awaiting_submission": (*_HANDOFF, "candidate", "pending"),
    # The requested rewrite task is a guard of the rows that fold its Result
    # (`REWRITE_REQUESTED`), not a requirement of the state.
    "handoff.preparing": (*_HANDOFF, "no_pending"),
    "handoff.waiting_human": (*_HANDOFF, "pending"),
    "handoff.waiting_upstream_pr": (*_HANDOFF, "pending"),
    "upstream_review.waiting_ci_or_review": (*_DEV, "upstream_pr", "no_pending"),
    "upstream_review.fix_needed": (*_DEV, "upstream_pr", "no_pending"),
    "upstream_review.agent_running": (*_DEV, "upstream_pr", "task", "no_pending", "not_paused"),
    "upstream_review.waiting_human": (*_DEV, "upstream_pr", "pending"),
    # A PR is tracked also for a record parked before development, which holds
    # no plan and may hold no fork: the pipeline never writes a tracked PR.
    TRACKING: ("upstream_pr", "no_pending"),
    TRACKING_WAIT: ("upstream_pr", "pending"),
    "release_wait.idle": ("merge", "no_pending"),
    "release_wait.waiting_human": ("merge", "pending"),
    "released.idle": ("merge", "not_paused"),
    "parked.idle": ("parked_reason",),
    "closed.idle": ("not_paused",),
}
for _key, _names in REQUIRES.items():
    from dataclasses import replace as _replace
    LIFECYCLE[_key] = _replace(LIFECYCLE[_key], requires=_names)


def requirement_problems(state: str, record: dict) -> list[tuple[str, str]]:
    """The invariants of ``state`` that ``record`` violates, with why."""
    found = []
    for name in LIFECYCLE[state].requires:
        why = INVARIANTS[name].check(record)
        if why:
            found.append((name, why))
    return found


FLAGS: dict[str, Flag] = {
    "paused": Flag(
        "paused",
        "A stop of a new task and writer admission, with its reason and who set it (a human or the controller) in `paused_reason` and `paused_by`. "
        "`pause` accepts an optional reason; a pause set by the controller always records one: `pause_on_identity_change` names it in the table, and "
        "`pause_on_processing_error` records the error. Setting it clears the requested task and records `paused_at`; a Result that arrives after "
        "the stop is not folded. Phase, activity, evidence, and pending feedback are kept. The one exception: setting it in an `agent_running` state "
        "leads to the state in which the task is due again, `planning.idle`, `development.fix_needed`, or `upstream_review.fix_needed`; "
        "`handoff.preparing` is kept, since its cleared rewrite task is due again there. In `handoff.awaiting_submission` and `handoff.waiting_upstream_pr`, `resume_pause` keeps the plan, candidate "
        "head, clean head, `handoff_request`, and the posted package. `verify_upstream_pr` binds to the upstream branch only, so the revision bump does "
        "not invalidate the posted package; `submit_upstream` and `retract_submission` also name the exact revision, so after the bump they name the "
        "new revision with the same head, as the tracking-issue entries offer them. A row that ends the contribution (`closed.idle`, "
        "`released.idle`) clears the flag.",
        {
            "pause": Transition(
                _C, "/upstreaming pause", (PAUSE_ALLOWED, "not terminal", ANY_REVISION),
                _E(task="clear", sets=(*_FLAG_FIELDS[:3], "paused_by=human"), clears=("paused_at_commit",)),
                description="A reason is optional; when given it is recorded in `paused_reason`. A pause the controller set is taken over: the stop "
                            "is then the human's (`paused_by` `human`), and the controller no longer resumes it after a change of the pipeline "
                            "code."),
            "pause_on_identity_change": Transition(
                _O, None, (NOT_PAUSED, "not terminal", "the observed upstream repository identity differs from the recorded one"),
                _E(task="clear", sets=("paused", "paused_at", "paused_reason=upstream_identity_changed", "paused_by=controller")),
                description="A contribution that is already paused is not paused again: the change sets nothing, so the flag keeps its reason and "
                            "who set it; no task is selected while the identity differs, and the first tick after the resume takes this row."),
            "pause_on_processing_error": Transition(
                _K, None, (NOT_PAUSED, "not terminal", PROCESSING_ERROR),
                _E(task="clear", sets=(*_FLAG_FIELDS[:3], "paused_by=controller", "paused_at_commit")),
                description="Everything the tick staged for the contribution and every effect it requested for it are discarded first, so the stop "
                            "is taken on the record as it was committed before the tick. `paused_reason` states the error class, the bounded and "
                            "sanitized message, and the run id. The tick continues with the other contributions. A contribution that is already "
                            "paused is not paused again. Commands posted for the contribution are left unconsumed for the tick. `paused_at_commit` "
                            "records the version of the pipeline code that ran, so the controller resumes the stop once that code changed."),
        },
        {
            "resume_pause": Transition(
                _C, RESUME, ("paused", EXACT_REVISION), _E(revision="bump", clears=_FLAG_FIELDS),
                description="A Result that landed during the pause no longer matches and takes `record_late_effect`. In a human wait the resume "
                            "clears the flag only: the reply states that the contribution still waits for a human and names the pending action, and "
                            "a second resume leaves the wait. No row leaves an ended contribution paused; a record that is paused and ended all the "
                            "same has the flag cleared by a resume and nothing else."),
        },
        {
            "planning.agent_running": "planning.idle",
            "development.agent_running": "development.fix_needed",
            "upstream_review.agent_running": "upstream_review.fix_needed",
        },
        {
            _C: "`resume`, `park`, `refresh`, `retract-pr`, `abandon`, and `track` "
                "apply; other commands are rejected. `resume` clears the flag first: it takes "
                "`resume_pause`. In a human wait a second `resume` then leaves the wait.",
            _O: "An observation that keeps the state and the revision is folded and saved (an "
                "explanation, a review comment fence); one that would move the record to "
                "another state (but one that ends it), bump the revision, or charge a budget is "
                "refused and read again after the resume, which takes the next step from what "
                "was saved.",
            _R: "The requested task was cleared, so a Result takes `record_late_effect`; a head "
                "its worker run pushed is recorded by head observation.",
            _K: "No launch, no task allocation, no budget charge; reminders are suppressed. "
                "The one tick row is the controller's resume of its own stop after a processing "
                "error, once the pipeline code changed.",
        },
        variants={
            "resume_pause": Transition(
                _K, None,
                ("paused", PAUSED_FOR_ERROR, PIPELINE_CHANGED),
                _E(revision="bump", clears=_FLAG_FIELDS),
                description="The controller retries a contribution it paused after a "
                            "processing error once the pipeline code changed since the pause "
                            "(`paused_at_commit` differs from the version that runs, or the "
                            "pause recorded none), with no counter: a retry that fails again "
                            "pauses at the new version and waits for the next change, or for a "
                            "human `resume`: the tick takes this row and then "
                            "`pause_on_processing_error` on the committed record. The effects "
                            "are those of the command."),
        },
    ),
}

BUDGETS: dict[str, Budget] = {
    "task_total": Budget(
        "retries.max_tasks_per_contribution", "one task allocation of any kind",
        "`budget.attempts_used`, counted per generation and started again by the resume that names `task_total`",
        ("exhaust_task_total", "exhaust_failed_tasks")),
    "failed_tasks": Budget(
        "retries.failed_tasks",
        "one agent task that did not end in a head whose tests pass, or in an accepted plan or submission rewrite: a rejected plan, proposal or "
        "rewrite, a pushed head (its tests are not known to pass yet), a rerun the worker asked for, or a run that ended, or never started, "
        "without a usable Result. A failure of the pipeline before the agent starts is not counted, and neither is a task that ends with a "
        "question for a human or whose branch moved under it",
        "`budget.failed_tasks`, the count of such tasks in a row: started again when tests pass on a head (`nominate_for_handoff`, "
        "`return_for_feedback`, `record_upstream_ci_pass`), when an actionable review is recorded while CI is awaited and no failure is recorded "
        "for the head (`record_actionable_review` in `development.waiting_ci` and `upstream_review.waiting_ci_or_review`), when a plan or a submission rewrite is accepted (`admit_development`, "
        "`accept_submission_rewrite`), by `/upstreaming refresh` (`refresh_planning`), and by the resume that names `failed_tasks`. A task is requested only while the count is below the limit, "
        "and a run without a usable Result gets a fresh task only while the count stays below it with that failure",
        ("exhaust_failed_tasks",)),
    "test_reruns": Budget(
        "retries.test_reruns",
        "one rerun of CI jobs on the exact head, for any reason: the failed jobs a repair worker asks to rerun, or jobs that were cancelled or "
        "lost their runner, which the collector reruns",
        "`budget.reruns.count`, counted for the head in `budget.reruns.head_sha` and started again whenever the recorded head changes and by "
        "the resume that names `test_reruns`",
        ("exhaust_test_reruns", "reject_patch_proposal")),
    "github_failures": Budget(
        "retries.github_failures",
        "one failed GitHub call or read of the step the contribution is in: a pass of the controller in which a call of an effect it makes "
        "itself (creating the fork and its development branch, opening the development PR, writing the upstream branch, posting the submission "
        "package) failed or its read-back did not match, or one failed read of the upstream repository or base branch without a definitive "
        "answer. Failed reads are counted at most once per spacing slot (`retries.source_unavailable_minutes` divided by "
        "`retries.github_failures`, counted from the first counted failure)",
        "`budget.github_failures.count`, the failures in a row since `budget.github_failures.since`, the last at `budget.github_failures.at`, of "
        "which `budget.github_failures.reads` were failed reads and `budget.github_failures.repository` of those could not read the repository "
        "itself. It starts again on the first success: the row that confirms the effect, a tick that reads the upstream while only failed reads "
        "are counted, and the resume that names `github_failures`. A failed call exhausts it by the count alone; a failed read exhausts it "
        "once `retries.source_unavailable_minutes` minutes have passed since the first counted failure and the count, that read included when it "
        "is counted, is reached: that read is never held back by the spacing",
        ("exhaust_github_failures",),
        infrastructure=True),
}

# The budgets also charged beside the table: a failed call of an effect takes
# no row, so no transition charges the counter for it; the pass that made the
# call counts it, and the exhaustion row reads it.
BESIDE_BUDGETS = frozenset({"github_failures"})

TERMINAL_STATES = frozenset(k for k, s in LIFECYCLE.items() if s.kind == "terminal")
# The phases and activities of the table's states, in table order: the record
# schema's `phase` and `activity` enums are generated from them.
PHASES = tuple(dict.fromkeys(k.split(".", 1)[0] for k in LIFECYCLE))
ACTIVITIES = tuple(dict.fromkeys(k.split(".", 1)[1] for k in LIFECYCLE))


class Edge(NamedTuple):
    """One table transition with its source and resolved target state."""

    source: str
    verb: str
    target: str
    transition: Transition


def state_phase(state: str) -> str:
    return state.split(".", 1)[0]


def resolve_target(state: str, to: str) -> str:
    return state if to == SELF else to


def state_edges(state: str, table: dict | None = None):
    """Yield an ``Edge`` for every transition leaving ``state``, in table order."""
    for (verb, to), t in (table or LIFECYCLE)[state].transitions.items():
        yield Edge(state, verb, resolve_target(state, to), t)


def table_edges(table: dict | None = None):
    """Yield an ``Edge`` for every table transition, in table order."""
    for state in table or LIFECYCLE:
        yield from state_edges(state, table)


def find_edge(state: str, verb: str, table: dict | None = None) -> Edge:
    """The transition ``verb`` from ``state``; the verb must lead to one target."""
    edges = [e for e in state_edges(state, table) if e.verb == verb]
    if len(edges) != 1:
        raise KeyError(f"{state} has {len(edges)} transitions {verb}")
    return edges[0]


def is_rule_row(edge: Edge) -> bool:
    """Whether a table row is the expansion of a rule."""
    rule = RULES.get(edge.verb)
    return rule is not None and edge.transition is rule.transition


def exhaustion_edges(budget: str):
    """The transitions taken when ``budget`` is exhausted: one of its
    exhaustion verbs whose row declares it (``Transition.exhausts``). The
    declaration, not the wording of a guard, decides it."""
    verbs = BUDGETS[budget].exhaustion_verbs
    for e in table_edges():
        if e.verb in verbs and budget in e.transition.exhausts:
            yield e


def resolve_node(node: str, verb: str) -> tuple[Transition, str]:
    """The transition ``verb`` from a diagram node and the node it leads to.

    ``node`` may carry a flag (``state+flag``). Setting a flag keeps the
    state, or follows ``set_moves``; clearing it keeps the state. A table
    transition keeps the flag unless it clears the flag's field or starts a
    new generation."""
    state, _, flag = node.partition("+")
    if flag and verb in FLAGS[flag].cleared_by:
        return FLAGS[flag].cleared_by[verb], state
    for name, f in FLAGS.items():
        if verb in f.set_by:
            return f.set_by[verb], f"{f.set_moves.get(state, state)}+{name}"
    edge = find_edge(state, verb)
    effects = edge.transition.effects
    keeps = flag and FLAGS[flag].field not in effects.clears and effects.generation == "keep"
    return edge.transition, f"{edge.target}+{flag}" if keeps else edge.target


def policy_value(policy: dict, key: str) -> Any:
    value: Any = policy
    for part in key.split("."):
        value = value[part]
    return value


def budget_limit(name: str, policy: dict) -> int:
    return int(policy_value(policy, BUDGETS[name].policy_key))


# --------------------------------------------------------------------------
# Diagram presentation metadata. Each diagram selects table states (``nodes``,
# in drawing order; phases are grouped in order of first appearance) and
# table transitions (``edges`` as ``(from_node, verb)``, in drawing order). A
# node written ``state+flag`` is ``state`` with that flag set. A diagram with
# ``rule`` draws that rule once, from a single node that stands for every
# state the rule applies in; rule rows are not repeated on every state.


@dataclass(frozen=True)
class Diagram:
    title: str | None
    nodes: tuple[str, ...]
    edges: tuple[tuple[str, str], ...]
    start: str | None = None
    start_verb: str | None = None
    ends: tuple[str, ...] = ()
    rule: str | None = None
    text: str = ""


@dataclass(frozen=True)
class DiagramSection:
    title: str
    text: str
    diagrams: tuple[Diagram, ...]


_SIMPLIFIED_NODES = (
    "queued.idle", "queued.provisioning", "queued.waiting_human", "planning.idle", "planning.agent_running", "planning.waiting_human",
    "development.fix_needed", "development.agent_running", "development.waiting_ci", "development.waiting_human", "handoff.awaiting_submission",
    "handoff.preparing", "handoff.waiting_upstream_pr", "upstream_review.waiting_ci_or_review", "upstream_review.fix_needed", "upstream_review.agent_running",
    "upstream_review.waiting_human", "release_wait.idle", "release_wait.waiting_human", "released.idle", "parked.idle", "closed.idle",
)

DIAGRAM_SECTIONS: tuple[DiagramSection, ...] = (
    DiagramSection(
        "Simplified state diagram",
        "This is the expected path when the fork is created, planning finds useful work, development CI becomes green, upstream accepts the "
        "contribution, and an official release publishes the required artifacts.",
        (
            Diagram(None, _SIMPLIFIED_NODES,
                    (
                        ("queued.idle", "begin_provisioning"),
                        ("queued.provisioning", "provision_fork"),
                        ("queued.provisioning", "require_provisioning_intervention"),
                        ("queued.waiting_human", "resume_provisioning"),
                        ("queued.idle", "withdraw_request"),
                        ("queued.provisioning", "withdraw_request"),
                        ("planning.idle", "withdraw_request"),
                        ("planning.idle", "dispatch_planning"),
                        ("planning.agent_running", "reject_plan"),
                        ("planning.agent_running", "exhaust_failed_tasks"),
                        ("planning.waiting_human", "resume_planning"),
                        ("planning.agent_running", "admit_development"),
                        ("planning.agent_running", "park_planning"),
                        ("planning.agent_running", "close_planning"),
                        ("development.fix_needed", "request_patch"),
                        ("development.fix_needed", "request_repair"),
                        ("development.agent_running", "record_pushed_patch"),
                        ("development.agent_running", "reject_patch_proposal"),
                        ("development.agent_running", "request_ci_rerun"),
                        ("development.waiting_ci", "record_ci_failure"),
                        ("development.waiting_ci", "record_actionable_review"),
                        ("development.fix_needed", "record_actionable_review"),
                        ("development.agent_running", "answer_feedback"),
                        ("development.waiting_human", "resume_development"),
                        ("development.waiting_ci", "nominate_for_handoff"),
                        ("development.waiting_ci", "return_for_feedback"),
                        ("handoff.awaiting_submission", "submit_upstream"),
                        ("handoff.preparing", "request_submission_rewrite"),
                        ("handoff.preparing", "accept_submission_rewrite"),
                        ("handoff.preparing", "confirm_clean_head"),
                        ("handoff.preparing", "accept_clean_head_ci"),
                        ("handoff.preparing", "confirm_submission_package"),
                        ("handoff.waiting_upstream_pr", "verify_upstream_pr"),
                        ("handoff.awaiting_submission", "record_actionable_review"),
                        ("handoff.preparing", "reject_submission_rewrite"),
                        ("handoff.preparing", "return_for_repair"),
                        ("handoff.waiting_upstream_pr", "retract_submission"),
                        ("upstream_review.waiting_ci_or_review", "record_upstream_ci_failure"),
                        ("upstream_review.waiting_ci_or_review", "record_actionable_review"),
                        ("upstream_review.waiting_ci_or_review", "record_explanation"),
                        ("upstream_review.fix_needed", "request_upstream_revision"),
                        ("upstream_review.fix_needed", "request_review_revision"),
                        ("upstream_review.agent_running", "record_pushed_revision"),
                        ("upstream_review.waiting_ci_or_review", "record_pr_closed_unmerged"),
                        ("upstream_review.waiting_human", "resume_upstream_review"),
                        ("upstream_review.waiting_human", "resume_upstream_revision"),
                        ("upstream_review.waiting_ci_or_review", "record_merge"),
                        ("upstream_review.waiting_human", "record_merge"),
                        ("release_wait.idle", "require_release_intervention"),
                        ("release_wait.waiting_human", "resume_release_observation"),
                        ("release_wait.idle", "verify_release"),
                        ("parked.idle", "restart_generation"),
                        ("parked.idle", "abandon"),
                    ),
                    start=INITIAL_STATE, start_verb=INITIAL_VERB, ends=("released.idle", "closed.idle"),
                    text="On both the development PR and the upstream PR, a CI failure keeps the contribution in its phase while a bounded repair is "
                         "prepared and tested, and an actionable review comment is included in the next repair. The worker reviews every development "
                         "patch in its own run before its run pushes it. Every comment on the development PR, at the submission gate too, is "
                         "carried by the next task, whose worker answers a question under the comment (`answer_feedback`) and makes a change "
                         "in a patch; an explanation-only comment on the upstream PR is recorded and linked from the event log of the website, "
                         "and nothing is answered there automatically. Transitions that apply in many states (`park_contribution`, `abandon`, `record_reminder`, "
                         "`record_late_effect`) are drawn once, under the rules below."),
        ),
    ),
    DiagramSection(
        "Provisioning and planning failure cases",
        "Provisioning and planning fail in different ways, and each case has its own recovery path. An infrastructure failure that exhausts its "
        "retries waits for a human; it never ends the generation.",
        (
            Diagram(
                "Failure case 1: planning finds no development path",
                ("planning.idle", "planning.agent_running", "development.fix_needed", "parked.idle", "queued.idle", "closed.idle"),
                (("planning.idle", "dispatch_planning"),
                 ("planning.agent_running", "admit_development"),
                 ("planning.agent_running", "park_planning"),
                 ("planning.agent_running", "close_planning"),
                 ("parked.idle", "restart_generation"),
                 ("parked.idle", "abandon")),
                start="planning.idle", ends=("closed.idle",),
                text="The verified plan decides between development, park, and close; a close is confirmed from PyPI by the reconciler, so a project "
                     "that is not released on PyPI is parked instead. `closed` is the single terminal phase for work that is not needed; the reason "
                     "is `terminal_reason`. A restart may record an `admission_override`; the new generation still runs complete planning."),
            Diagram(
                "Failure case 2: the Result has no usable plan",
                ("planning.idle", "planning.agent_running", "planning.waiting_human", "development.fix_needed"),
                (("planning.idle", "dispatch_planning"),
                 ("planning.agent_running", "reject_plan"),
                 ("planning.idle", "exhaust_failed_tasks"),
                 ("planning.waiting_human", "resume_planning"),
                 ("planning.agent_running", "admit_development")),
                start="planning.idle",
                text="`reject_plan` counts the run in `failed_tasks` and returns to `planning.idle`, where planning runs again while the counter "
                     "remains and `exhaust_failed_tasks` waits for a human once it is spent; a Result without a plan counts like an invalid one. "
                     "An incomplete artifact is never adopted by hand."),
            Diagram(
                "Failure case 3: the planner run has an infrastructure failure",
                ("planning.idle", "planning.agent_running", "planning.waiting_human", "parked.idle"),
                (("planning.idle", "dispatch_planning"),
                 ("planning.agent_running", "allocate_task_retry"),
                 ("planning.agent_running", "reallocate_after_pipeline_failure"),
                 ("planning.agent_running", "exhaust_failed_tasks"),
                 ("planning.idle", "exhaust_task_total"),
                 ("planning.waiting_human", "resume_planning"),
                 ("planning.waiting_human", "park_contribution")),
                start="planning.idle",
                text="The recovery of a run that ended, or never started, without a usable Result is automatic within `failed_tasks`. A task whose "
                     "run ended is never launched again under the same identity. Every task allocation also charges `task_total`. A run that failed "
                     "before its agent for the pipeline, or that no runner picked up, charges nothing (`reallocate_after_pipeline_failure`)."),
            Diagram(
                "Failure case 4: the fork or its development branch cannot be created",
                ("queued.idle", "queued.provisioning", "queued.waiting_human", "planning.idle", "parked.idle"),
                (("queued.idle", "begin_provisioning"),
                 ("queued.provisioning", "provision_fork"),
                 ("queued.provisioning", "record_provisioning_failure"),
                 ("queued.provisioning", "require_provisioning_intervention"),
                 ("queued.waiting_human", "resume_provisioning"),
                 ("queued.waiting_human", "park_contribution")),
                start="queued.idle",
                text="The controller creates the fork and the development branch itself, in the pass that takes `provision_fork`, and reads both "
                     "back: planning does not start without them. A temporary failure (a failed read, a write whose answer is not a definite "
                     "refusal, a fork GitHub has not finished creating) keeps the request in `queued.provisioning` and is charged to "
                     "`github_failures`; the next pass tries again and reuses what an earlier pass created. A definite failure, or the exhaustion "
                     "of `github_failures`, waits for a human, whose resume returns to `queued.idle`. A branch an earlier generation left is moved "
                     "to the bound base commit; the branch of a record that names its fork is kept. A workflow "
                     "that must not run on the fork and that GitHub has not registered yet does not hold the request: it is recorded in "
                     "`workflows_to_disable`, and a later pass disables it once GitHub lists it (`workflows_to_disable_recorded`, beside the table)."),
        ),
    ),
    DiagramSection(
        "Development and repair cases",
        "Development is one bounded loop around the same development PR. A worker implements a patch and reviews it with fresh reviewers in the same "
        "run (the review loop, at most 3 rounds), its run pushes it to the fork, the controller accepts it once it reads the head on the branch and "
        "the checks made after the push pass, and CI plus authorized review evaluate the exact head. Only `nominate_for_handoff` leaves development "
        "forward.",
        (
            Diagram(
                "Success case: patch, review loop, push, CI, and handoff",
                ("development.fix_needed", "development.agent_running", "development.waiting_ci", "handoff.awaiting_submission"),
                (("development.fix_needed", "request_patch"),
                 ("development.agent_running", "record_pushed_patch"),
                 ("development.waiting_ci", "nominate_for_handoff")),
                start="development.fix_needed",
                text="Every task carries its history: every plan, the report and the patch of every earlier attempt, the CI runs that followed them "
                     "with the output of their failing jobs, and the owner's steering from the tracking issue and the pull requests. A repair after "
                     "failing CI reads the report of the worker whose head failed.\n\nThe worker commits the patch and runs a review loop on it with "
                     "the `subagent` tool of `pi-subagents` (at most 3 rounds: fresh reviewers (read only), then a fix pass while a P0 or a P1 fix "
                     "worth doing is found); its report records the loop. The worker run pushes the commits to `riscv64-dev` with a token for that "
                     "one fork, and `record_pushed_patch` folds its Result once the controller reads the head on the branch and the checks made "
                     "after the push pass.\n\n`development.fix_needed` is the one state in which a development task is due, and it is entered only "
                     "after `provision_fork` and `admit_development`: no patch is proposed before the fork exists. `request_repair` applies while a "
                     "failing CI job is recorded for the head; `request_patch` applies otherwise "
                     "(the first patch, a rejected proposal, a repair driven only by review feedback). Both charge `task_total` and need write "
                     "admission. Every applicable build and test job must execute and pass on the exact head."),
            Diagram(
                "Failure case 1: patch proposal or task failure",
                ("development.fix_needed", "development.agent_running", "development.waiting_human"),
                (("development.fix_needed", "request_patch"),
                 ("development.agent_running", "reject_patch_proposal"),
                 ("development.agent_running", "discard_stale_patch"),
                 ("development.agent_running", "require_clarification"),
                 ("development.fix_needed", "request_repair"),
                 ("development.agent_running", "allocate_task_retry"),
                 ("development.agent_running", "reallocate_after_pipeline_failure"),
                 ("development.agent_running", "exhaust_failed_tasks"),
                 ("development.waiting_human", "resume_development")),
                start="development.fix_needed",
                text="Task recovery and bounded repair are automatic. A task exhaustion waits for a human in development, and so does a question of "
                     "the worker (`require_clarification`, charging nothing). A rejected proposal, a replan, and a resume keep the pending "
                     "feedback."),
            Diagram(
                "Failure case 2: a pushed patch fails a check, or the push does not land",
                ("development.agent_running", "development.fix_needed", "development.waiting_human", "development.waiting_ci"),
                (("development.agent_running", "record_pushed_patch"),
                 ("development.agent_running", "reject_pushed_patch"),
                 ("development.agent_running", "allocate_task_retry"),
                 ("development.agent_running", "exhaust_failed_tasks"),
                 ("development.agent_running", "discard_stale_patch"),
                 ("development.waiting_human", "resume_development"),
                 ("development.fix_needed", "request_repair")),
                start="development.agent_running",
                text="The checks that remain after the push (the review loop, the riscv64 reproduction, the commit rules and the admitted scope) run "
                     "on the pushed head; a failure records that head and returns to `development.fix_needed` (`reject_pushed_patch`), where the "
                     "next repair starts from it. A push that did not land leaves the task without a usable Result, and a fresh task is allocated "
                     "within `failed_tasks`. A branch that moved away replans."),
            Diagram(
                "The development PR",
                ("development.agent_running", "development.fix_needed", "development.waiting_ci",
                 "development.waiting_human"),
                (("development.agent_running", "open_development_pr"),
                 ("development.agent_running", "exhaust_github_failures"),
                 ("development.agent_running", "record_pushed_patch"),
                 ("development.fix_needed", "open_development_pr"),
                 ("development.fix_needed", "exhaust_github_failures"),
                 ("development.waiting_ci", "open_development_pr"),
                 ("development.waiting_ci", "exhaust_github_failures"),
                 ("development.waiting_human", "resume_development")),
                start="development.agent_running",
                text="CI is awaited only on a development PR: `development.waiting_ci` requires "
                     "it. The controller opens the PR of a pushed head without one itself, in "
                     "its own pass and with a token minted for the one fork, in the state the "
                     "head is in: in `development.agent_running` once it reads the pushed head "
                     "on the branch, where the Result is folded (`record_pushed_patch`) only "
                     "once the PR is recorded, and in `development.fix_needed` for a head on "
                     "the branch that no PR shows, where the row enters the CI wait. The "
                     "controller reads first and adopts a PR that carries the marker of the "
                     "contribution; otherwise it creates the PR, and reads it back. "
                     "`open_development_pr` is taken only on that read-back. A failed call "
                     "takes no row and is counted in `github_failures`; when the count is spent "
                     "the contribution waits for a human (`development_pr_not_opened`), and "
                     "`resume_development` returns to `development.fix_needed`, where the PR "
                     "is opened again. A loaded record that waits for CI on a head without a "
                     "PR gets it in `development.waiting_ci` too (its invariant is healed by "
                     "this row, and the same wait is taken there once the calls are spent). The controller also "
                     "starts CI on a recorded PR whose head got no workflow run, by closing "
                     "and reopening the PR once per head, beside the table."),
            Diagram(
                "Failure case 3: the review loop leaves a P0 finding open",
                ("development.fix_needed", "development.agent_running", "development.waiting_ci"),
                (("development.fix_needed", "request_patch"),
                 ("development.agent_running", "reject_pushed_patch"),
                 ("development.agent_running", "record_pushed_patch"),
                 ("development.fix_needed", "request_repair")),
                start="development.fix_needed",
                text="The worker reviews its patch with fresh reviewers in at most 3 rounds and records every finding in its report. A P0 finding "
                     "still open when the loop ends (the third round, or the deadline of the run) is a rejected patch: its head is recorded and "
                     "`reject_pushed_patch` returns to `development.fix_needed`, charging `failed_tasks`. Only a later round of fresh reviewers can "
                     "close a P0 finding; the worker never closes one itself. An accepted pushed patch is counted too: only tests that pass on a "
                     "head start `failed_tasks` again."),
            Diagram(
                "Failure case 4: internal PR CI or review failure",
                ("development.waiting_ci", "development.fix_needed", "development.agent_running", "development.waiting_human",
                 "handoff.awaiting_submission"),
                (("development.waiting_ci", "record_ci_failure"),
                 ("development.waiting_ci", "record_ci_cancelled"),
                 ("development.waiting_ci", "record_actionable_review"),
                 ("development.fix_needed", "record_actionable_review"),
                 ("development.fix_needed", "request_repair"),
                 ("development.agent_running", "answer_feedback"),
                 ("development.agent_running", "record_pushed_patch"),
                 ("development.agent_running", "request_ci_rerun"),
                 ("development.waiting_ci", "nominate_for_handoff"),
                 ("development.waiting_ci", "rerun_interrupted_ci"),
                 ("development.waiting_ci", "exhaust_test_reruns"),
                 ("development.waiting_ci", "require_head_ci"),
                 ("development.waiting_human", "resume_ci"),
                 ("development.waiting_human", "record_actionable_review"),
                 ("development.waiting_ci", "record_head_change"),
                 ("development.fix_needed", "record_head_change"),
                 ("development.waiting_ci", "return_for_feedback"),
                 ("development.waiting_ci", "record_pr_mismatch")),
                start="development.waiting_ci",
                text="Build and test failures, cancelled jobs and actionable comments request repair automatically. A job cancelled because no "
                     "runner took it, because GitHub does not offer its runner, or for a cause not known is a failure for the repair worker "
                     "(`record_ci_cancelled`): it disables the jobs that got no runner on the fork in a `{debug}` commit, fixes a cancel the series "
                     "causes, or reports a failure not caused by the patch. A job the fail-fast strategy of its matrix or a concurrency group "
                     "cancelled is no outcome. The repair worker classifies a failure: one not "
                     "caused by the patch takes `request_ci_rerun` within `test_reruns`. The collector reruns on its own only jobs that "
                     "lost their runner, within the same `test_reruns` per head; after that a human resumes with `resume_ci`, after which "
                     "the collector reruns the jobs again, or reviews the development PR, which ends the wait by itself "
                     "(`record_actionable_review`) and requests a task that answers the review. The one rerun count is kept for the current head in `budget.reruns` and starts again "
                     "whenever the recorded head changes. The task request carries the pending feedback present at allocation, and "
                     "`record_pushed_patch` clears exactly that feedback. A task that carries feedback never takes `request_ci_rerun`. "
                     "A comment that only asks a question is feedback too: the task that carries it answers it under the comment, and "
                     "`answer_feedback` keeps the head, the revision and the CI evidence and charges nothing. A push to the development branch while "
                     "CI is awaited or a task is due records the new head and waits for its CI. Passing CI while feedback is pending returns to "
                     "`development.fix_needed` (`return_for_feedback`), so a push while a task is due for a review never strands the review. Passing "
                     "CI on a series that does not meet a series requirement of the plan (a path it must change, such as a changelog entry) returns "
                     "there too (`return_for_feedback`), with the unmet requirements as the feedback of the next task."),
            Diagram(
                "Failure case 5: tasks keep failing",
                ("development.fix_needed", "development.agent_running", "development.waiting_human", "queued.idle"),
                (("development.fix_needed", "request_repair"),
                 ("development.fix_needed", "exhaust_failed_tasks"),
                 ("development.waiting_human", "resume_development"),
                 ("development.waiting_human", "refresh_planning")),
                start="development.fix_needed",
                text="Exhaustion is decided at `development.fix_needed`. When `failed_tasks` is exhausted while "
                     "`task_total` remains, `exhaust_failed_tasks` waits for a human; no planning runs again on its own. The human comments on "
                     "the tracking issue and resumes, which starts the counter again and requests a task that carries the comment, or posts "
                     "`/upstreaming refresh`, the only way a plan is made again. `failed_tasks` counts every task since tests last passed on a "
                     "head, whatever job failed."),
            Diagram(
                "Failure case 6: the task budget is exhausted",
                ("development.fix_needed", "development.agent_running", "development.waiting_human", "parked.idle"),
                (("development.fix_needed", "request_repair"),
                 ("development.fix_needed", "exhaust_task_total"),
                 ("development.waiting_human", "resume_development"),
                 ("development.waiting_human", "park_contribution")),
                start="development.fix_needed",
                text="When `task_total` is exhausted at `development.fix_needed`, `exhaust_task_total` waits for a human and names `task_total` in "
                     "`pending_human_action.counter`, whatever `failed_tasks` holds. The reply states the number of task allocations spent in "
                     "this generation and names both `/upstreaming resume` and `/upstreaming park`. One resume starts `task_total` again and returns "
                     "to `development.fix_needed`; `failed_tasks` is not started again."),
            Diagram(
                "Failure case 7: development must be re-planned",
                ("development.waiting_ci", "development.fix_needed", "development.waiting_human", "queued.idle", "planning.agent_running"),
                (("development.waiting_ci", "refresh_planning"),
                 ("development.fix_needed", "refresh_planning"),
                 ("development.waiting_human", "refresh_planning"),
                 ("planning.agent_running", "admit_development")),
                text="`refresh` runs complete planning without deleting the fork or development PR: `provision_fork` reuses them from "
                     "`queued.provisioning`. A refreshed plan that decides to develop returns to `development.fix_needed` on the existing fork."),
        ),
    ),
    DiagramSection(
        "Pause, waiting-human, and park cases",
        "Pause keeps the lifecycle phase and activity. `waiting_human` is entered automatically when a specific failure or external prerequisite "
        "needs operator action. Park means the approach is not working or a human said stop; it ends the current generation, and refresh from parked "
        "performs a clean reset. A Result is reused only while the pipeline ran continuously: after a pause, a human wait, or a park, the next step "
        "is a fresh task. A stop therefore clears the requested task, so no Result is folded after it.",
        (
            Diagram(
                "Success case 1: temporary pause and resume", ("development.waiting_ci", "development.waiting_ci+paused"),
                (("development.waiting_ci", "pause"),
                 ("development.waiting_ci", "pause_on_identity_change"),
                 ("development.waiting_ci", "pause_on_processing_error"),
                 ("development.waiting_ci+paused", "resume_pause")),
                start="development.waiting_ci",
                text="There is one flag, `paused`, with its reason and who set it. A human sets it with `pause`, with an optional reason; the "
                     "controller sets it when the upstream identity changes, and after an unexpected error while it processed the contribution, and "
                     "always records the reason. `resume_pause` bumps the revision. An effect that passed its final publication check before the "
                     "pause may finish and is reconciled normally."),
            Diagram(
                "Success case 2: pause while a task is requested",
                ("development.agent_running", "development.fix_needed+paused", "development.fix_needed"),
                (("development.agent_running", "pause"), ("development.fix_needed+paused", "resume_pause")), start="development.agent_running",
                text="Pause clears the requested task, so the state in which that task is due again is entered. A Result that lands during the pause "
                     "takes `record_late_effect`; after the resume, a fresh task is requested."),
            Diagram(
                "Failure case 1: waiting for operator action or an external prerequisite",
                ("development.agent_running", "development.waiting_human", "development.fix_needed", "parked.idle"),
                (("development.agent_running", "exhaust_failed_tasks"),
                 ("development.waiting_human", "resume_development"),
                 ("development.waiting_human", "park_contribution")),
                start="development.agent_running",
                text="The controller records the concrete reason in `pending_human_action`. Correct the stated problem first, then resume with the "
                     "exact revision. A contribution that is also paused needs two resumes: the first clears the flag and its reply names the "
                     "pending action, the second leaves the wait. When an exhausted budget caused the wait, the resume starts again the one counter "
                     "named in `pending_human_action.counter` (both repair counters when it names one of them)."),
            Diagram(
                "Failure case 2: the upstream base branch is missing or cannot be read",
                ("queued.idle", "queued.provisioning", "planning.idle", "planning.waiting_human", "queued.waiting_human", "development.fix_needed",
                 "development.waiting_human", "handoff.preparing", "handoff.waiting_human", "upstream_review.fix_needed",
                 "upstream_review.waiting_human"),
                (("queued.idle", "require_base_branch"),
                 ("queued.idle", "exhaust_github_failures"),
                 ("queued.provisioning", "require_base_branch"),
                 ("queued.provisioning", "exhaust_github_failures"),
                 ("planning.idle", "require_base_branch"),
                 ("planning.idle", "exhaust_github_failures"),
                 ("planning.waiting_human", "resume_planning"),
                 ("queued.waiting_human", "resume_provisioning"),
                 ("development.fix_needed", "require_base_branch"),
                 ("development.fix_needed", "exhaust_github_failures"),
                 ("development.waiting_human", "resume_development"),
                 ("handoff.preparing", "record_source_unavailable"),
                 ("handoff.preparing", "require_base_branch"),
                 ("handoff.preparing", "exhaust_github_failures"),
                 ("handoff.waiting_human", "resume_handoff"),
                 ("upstream_review.fix_needed", "require_base_branch"),
                 ("upstream_review.fix_needed", "exhaust_github_failures"),
                 ("upstream_review.waiting_human", "resume_upstream_revision"),
                 ("planning.waiting_human", "resume_upstream_read"),
                 ("queued.waiting_human", "resume_upstream_read"),
                 ("development.waiting_human", "resume_upstream_read"),
                 ("handoff.waiting_human", "resume_upstream_read"),
                 ("upstream_review.waiting_human", "resume_upstream_read")),
                text="Where a task or the fork provisioning is due, the collector reads the upstream base branch. When GitHub answers that it does "
                     "not exist, or redirects it to the branch it was renamed to, the contribution waits for a human in its phase at once; a read "
                     "that fails otherwise (network, server error, rate limit) is retried within `github_failures`, which counts at most one failed "
                     "read per spacing slot and is exhausted by the first failed read once both its minimum time has passed and its small count is "
                     "reached, and its exhaustion leads to the same wait. A wait that failed reads caused heals itself: the upstream is still read, "
                     "and `resume_upstream_read` ends the wait once it can be read again. A wait the upstream's own answer caused is not read again "
                     "until an authorized resume is posted. A resume once the branch exists again continues; to target another branch, the "
                     "contribution is parked first and then restarted with `/upstreaming refresh branch=NAME`. In upstream review, a branch renamed "
                     "while the upstream PR is open is followed without a human (failure case 6 of upstream review)."),
            Diagram(
                "Failure case 3: the upstream repository cannot be read",
                ("queued.idle", "queued.provisioning", "planning.idle", "planning.waiting_human", "queued.waiting_human", "development.fix_needed",
                 "development.waiting_human", "handoff.preparing", "handoff.waiting_human", "upstream_review.fix_needed",
                 "upstream_review.waiting_human"),
                (("queued.idle", "exhaust_github_failures"),
                 ("queued.provisioning", "exhaust_github_failures"),
                 ("planning.idle", "exhaust_github_failures"),
                 ("planning.waiting_human", "resume_planning"),
                 ("planning.waiting_human", "resume_upstream_read"),
                 ("queued.waiting_human", "resume_provisioning"),
                 ("queued.waiting_human", "resume_upstream_read"),
                 ("development.fix_needed", "exhaust_github_failures"),
                 ("development.waiting_human", "resume_development"),
                 ("development.waiting_human", "resume_upstream_read"),
                 ("handoff.preparing", "exhaust_github_failures"),
                 ("handoff.waiting_human", "resume_handoff"),
                 ("handoff.waiting_human", "resume_upstream_read"),
                 ("upstream_review.fix_needed", "exhaust_github_failures"),
                 ("upstream_review.waiting_human", "resume_upstream_revision"),
                 ("upstream_review.waiting_human", "resume_upstream_read")),
                text="When most failed reads of the retry window could not read the repository itself (deleted, made private, or the token lost "
                     "access), the exhaustion of `github_failures`, `exhaust_github_failures`, waits with the pending action `upstream_unavailable` "
                     "and the counter `github_failures`. The wait is still read, and once the repository can be read again, `resume_upstream_read` "
                     "(drawn in failure case 2) ends it. A repository that GitHub answers for under another name (renamed or transferred) is no "
                     "failure: it is read under that name, and the record follows it."),
            Diagram(
                "Failure case 4: park, then restart as a clean generation or abandon",
                ("development.fix_needed", "parked.idle", "queued.idle", "closed.idle"),
                (("development.fix_needed", "park_contribution"),
                 ("parked.idle", "record_late_effect"),
                 ("parked.idle", "restart_generation"),
                 ("parked.idle", "abandon")),
                start="development.fix_needed", ends=("closed.idle",),
                text="`restart_generation` is accepted only when no "
                     "publication is pending, and no upstream PR is open. It bumps the generation, "
                     "clears mutable lifecycle state, and starts at `queued.idle`. A requested task "
                     "carries its generation, so a Result of the ended generation is never folded "
                     "or published. Nothing here closes PRs, deletes branches, or deletes "
                     "repositories."),
        ),
    ),
    DiagramSection(
        "Handoff, upstream review, and release cases",
        "The submission request is bound to one exact revision and candidate head. Development happens on the development branch, which the handoff "
        "never changes, and the development PR stays open. An uncredentialed worker shapes the series and the pull request text after the project's "
        "guidelines and reviews them with fresh reviewers; trusted code checks it, builds the upstream branch from it, and prepares the submission "
        "package. The Apps do not open the upstream PR.",
        (
            Diagram(
                "Success case 1: one command rewrites and reviews the series, builds the upstream branch, and publishes a prefilled PR package that "
                "a human submits",
                ("development.waiting_ci", "handoff.awaiting_submission", "handoff.preparing", "handoff.waiting_upstream_pr",
                 "upstream_review.waiting_ci_or_review"),
                (("development.waiting_ci", "nominate_for_handoff"),
                 ("handoff.awaiting_submission", "record_reminder"),
                 ("handoff.awaiting_submission", "submit_upstream"),
                 ("handoff.preparing", "request_submission_rewrite"),
                 ("handoff.preparing", "accept_submission_rewrite"),
                 ("handoff.preparing", "confirm_clean_head"),
                 ("handoff.preparing", "accept_clean_head_ci"),
                 ("handoff.preparing", "confirm_submission_package"),
                 ("handoff.waiting_upstream_pr", "record_reminder"),
                 ("handoff.waiting_upstream_pr", "verify_upstream_pr")),
                text="`submit-upstream` is the only submission command. The rewrite task reads the plan's contribution guidelines and the non-debug "
                     "commits of the approved development series; the project's contributing instructions take precedence over the pipeline's for "
                     "content and style. It returns the reshaped series and the upstream PR title and description written after the pull request "
                     "template. Trusted code checks that every commit of the series is valid upstream, that its tree is the tree of the approved "
                     "series without its debug commits, the attribution trailers, the plan's measurable commit rules, and the template's required "
                     "sections. In the same run the worker reviewed that series and text with fresh reviewers (the review loop, at most 3 rounds) "
                     "against the reviewers' expectations, and its report names no P0 finding left open. Trusted code then creates the upstream "
                     "branch from the series, or replaces it under a lease, never while an upstream PR is open from it. The human follows the "
                     "prefilled link and opens the PR under their own identity; observation verifies it before `upstream_review`. Both human steps "
                     "are reminded."),
            Diagram(
                "Failure case 1: pre-submission changes versus the locked upstream-PR wait",
                ("handoff.awaiting_submission", "handoff.preparing", "handoff.waiting_upstream_pr", "development.fix_needed",
                 "development.waiting_ci", "queued.idle"),
                (("handoff.awaiting_submission", "submit_upstream"),
                 ("handoff.preparing", "request_submission_rewrite"),
                 ("handoff.preparing", "accept_submission_rewrite"),
                 ("handoff.preparing", "confirm_clean_head"),
                 ("handoff.preparing", "rerun_interrupted_ci"),
                 ("handoff.awaiting_submission", "return_for_repair"),
                 ("handoff.awaiting_submission", "record_ci_cancelled"),
                 ("handoff.awaiting_submission", "record_actionable_review"),
                 ("development.fix_needed", "record_actionable_review"),
                 ("handoff.awaiting_submission", "record_head_change"),
                 ("handoff.preparing", "reject_submission_rewrite"),
                 ("handoff.preparing", "return_for_repair"),
                 ("handoff.preparing", "accept_clean_head_ci"),
                 ("handoff.awaiting_submission", "refresh_planning"),
                 ("handoff.waiting_upstream_pr", "record_audit_observation"),
                 ("handoff.waiting_upstream_pr", "retract_submission"),
                 ("handoff.waiting_upstream_pr", "refresh_planning")),
                start="handoff.awaiting_submission",
                text="Before the package is posted, a changed candidate head, a rewrite that fails the trusted check or leaves a P0 finding of its "
                     "review open, a rewritten series that does not rebuild, a lease conflict on the upstream branch, blocking CI on the clean head, "
                     "or an upstream branch that no longer resolves to the clean head when the package is about to be posted returns to development; "
                     "blocking CI on the clean head records its failing evidence, which names the candidate head it was built from, so the repair "
                     "names the failing job; a failed rewrite records its reasons as the pending feedback of the next development task, and nothing "
                     "is posted. At the gate, a CI failure on the candidate head takes `return_for_repair` and records the failing evidence; a job "
                     "cancelled there takes `record_ci_cancelled`, as in development; an "
                     "actionable review takes `record_actionable_review` and records the feedback; the guards are exclusive, and the failure applies "
                     "first; a review observed with the failure is then recorded in `development.fix_needed`. A comment that asks a question "
                     "is review feedback too: the worker answers it, and `answer_feedback` returns to the gate once CI on the unchanged head "
                     "is observed again. `handoff.waiting_upstream_pr` is locked: only `verify_upstream_pr`, "
                     "`retract_submission`, and `refresh_planning` leave it, and none of them changes the upstream branch."),
            Diagram(
                "Failure case 2: a handoff step fails repeatedly or needs a human",
                ("handoff.preparing", "handoff.waiting_human", "handoff.waiting_upstream_pr", "queued.idle"),
                (("handoff.preparing", "exhaust_task_total"),
                 ("handoff.preparing", "exhaust_failed_tasks"),
                 ("handoff.preparing", "allocate_task_retry"),
                 ("handoff.preparing", "reallocate_after_pipeline_failure"),
                 ("handoff.waiting_human", "resume_handoff"),
                 ("handoff.preparing", "request_submission_rewrite"),
                 ("handoff.preparing", "accept_submission_rewrite"),
                 ("handoff.preparing", "expire_submission_rewrite"),
                 ("handoff.preparing", "exhaust_github_failures"),
                 ("handoff.preparing", "require_branch_intervention"),
                 ("handoff.preparing", "confirm_clean_head"),
                 ("handoff.preparing", "exhaust_test_reruns"),
                 ("handoff.preparing", "require_clean_head_ci"),
                 ("handoff.preparing", "accept_clean_head_ci"),
                 ("handoff.preparing", "confirm_submission_package"),
                 ("handoff.waiting_human", "refresh_planning")),
                start="handoff.preparing",
                text="The rewrite task, the lease write of the upstream branch, the reruns of "
                     "interrupted CI, and the package are each tried again within their budget "
                     "(a failed call of the controller takes no row and is counted in "
                     "`github_failures`) and then "
                     "wait for a human in the one `handoff.waiting_human`; a pull request that "
                     "is open from the upstream branch, or a missing development branch, waits there at once. "
                     "A rewritten series whose artifact expires before the upstream branch is built "
                     "leads back to a fresh rewrite, never to an endless wait. `pending_human_action` names the cause, and "
                     "the one resume, `resume_handoff`, returns to `handoff.preparing`, where the step to do again "
                     "follows from what the record holds. CI that "
                     "never runs on the clean head of the upstream branch waits there too, after a bounded "
                     "wait. When the series itself must change (CI cannot run on a clean head that differs from the candidate "
                     "head in more than workflow files), `/upstreaming refresh` leaves the wait for complete planning instead; it "
                     "clears what the handoff recorded and is refused while a pull request is open from the upstream branch. "
                     "Recovery does not need another `submit-upstream`."),
            Diagram(
                "Success case 2: upstream review, merge, and release", ("upstream_review.waiting_ci_or_review", "release_wait.idle", "released.idle"),
                (("upstream_review.waiting_ci_or_review", "record_merge"), ("release_wait.idle", "verify_release")), start="upstream_review.waiting_ci_or_review",
                ends=("released.idle",),
                text="Merge enters `release_wait`; it is not terminal success. Only verified release coverage enters `released`."),
            Diagram(
                "Failure case 3: upstream CI or actionable review needs a revision",
                ("upstream_review.waiting_ci_or_review", "upstream_review.fix_needed", "upstream_review.agent_running", "upstream_review.waiting_human"),
                (("upstream_review.waiting_ci_or_review", "record_upstream_ci_failure"),
                 ("upstream_review.waiting_ci_or_review", "record_upstream_ci_pass"),
                 ("upstream_review.waiting_ci_or_review", "record_actionable_review"),
                 ("upstream_review.waiting_ci_or_review", "record_explanation"),
                 ("upstream_review.fix_needed", "request_upstream_revision"),
                 ("upstream_review.fix_needed", "request_review_revision"),
                 ("upstream_review.agent_running", "record_pushed_revision"),
                 ("upstream_review.agent_running", "reject_patch_proposal"),
                 ("upstream_review.agent_running", "reject_pushed_revision"),
                 ("upstream_review.agent_running", "replan_revision"),
                 ("upstream_review.agent_running", "require_reviewer_answer"),
                 ("upstream_review.agent_running", "require_clarification"),
                 ("upstream_review.fix_needed", "exhaust_failed_tasks"),
                 ("upstream_review.fix_needed", "exhaust_task_total"),
                 ("upstream_review.waiting_human", "resume_upstream_review"),
                 ("upstream_review.waiting_human", "resume_upstream_revision")),
                start="upstream_review.waiting_ci_or_review",
                text="A revision task carries the same history as a development task, including the reviews of upstream maintainers. Automated "
                     "upstream revisions require that the upstream PR head is the controlled fork ref. `request_upstream_revision` applies while a "
                     "failing CI job is recorded for the head; `request_review_revision` applies to a revision "
                     "driven only by review feedback. Both charge `task_total`. An accepted pushed revision clears exactly the feedback its task "
                     "carried. Every revision task is counted in `failed_tasks` until tests pass on the upstream PR head "
                     "(`record_upstream_ci_pass`). When the worker reports that no change is needed, a human "
                     "answers the reviewer; `resume_upstream_review` then clears the pending feedback and returns to `upstream_review.waiting_ci_or_review` "
                     "without a requesting task. After a budget is exhausted, `resume_upstream_revision` starts again the one counter named in "
                     "`pending_human_action.counter`. A CI failure is recorded once per head and "
                     "set of failing jobs. Upstream CI is never rerun by the pipeline."),
            Diagram(
                "Failure case 4: a revision task fails, or its push does not land",
                ("upstream_review.agent_running", "upstream_review.waiting_human", "upstream_review.fix_needed"),
                (("upstream_review.agent_running", "allocate_task_retry"),
                 ("upstream_review.agent_running", "reallocate_after_pipeline_failure"),
                 ("upstream_review.agent_running", "exhaust_failed_tasks"),
                 ("upstream_review.waiting_human", "resume_upstream_revision")),
                start="upstream_review.agent_running",
                text="Every exhaustion in upstream review waits for a human in `upstream_review.waiting_human`; nothing parks from upstream review "
                     "automatically."),
            Diagram(
                "Failure case 5: the upstream PR is closed or its head changes",
                ("upstream_review.waiting_ci_or_review", "upstream_review.waiting_human", "parked.idle"),
                (("upstream_review.waiting_ci_or_review", "record_pr_closed_unmerged"),
                 ("upstream_review.waiting_ci_or_review", "record_head_change"),
                 ("upstream_review.waiting_human", "resume_upstream_review"),
                 ("upstream_review.waiting_human", "park_contribution")),
                start="upstream_review.waiting_ci_or_review",
                text="The pipeline does not reopen the PR or create a replacement. `resume_upstream_review` returns to `upstream_review.waiting_ci_or_review` "
                     "after a head change, and after a closed PR once it is observed open again or merged. `resume_upstream_revision` applies only "
                     "when a revision task failed. Human triage either resumes or parks."),
            Diagram(
                "Failure case 6: the base branch is renamed while the upstream PR is open",
                ("upstream_review.waiting_ci_or_review", "upstream_review.fix_needed", "upstream_review.waiting_human"),
                (("upstream_review.waiting_ci_or_review", "follow_renamed_base"),
                 ("upstream_review.fix_needed", "follow_renamed_base"),
                 ("upstream_review.waiting_human", "resume_renamed_base")),
                start="upstream_review.waiting_ci_or_review",
                text="GitHub retargets an open PR when its base branch is renamed. Once the verified upstream PR targets the new name and that "
                     "branch still contains the recorded base commit, the record follows the rename and the tracking issue states it. A contribution "
                     "that already waits because of the rename leaves the wait the same way, without a resume."),
            Diagram(
                "Tracking case: the change reaches the upstream through a PR the pipeline cannot write",
                (TRACKING, TRACKING_WAIT, "release_wait.idle"),
                ((TRACKING, "record_merge"),
                 (TRACKING, "record_pr_closed_unmerged"),
                 (TRACKING_WAIT, "resume_tracking"),
                 (TRACKING_WAIT, "record_merge")),
                start=TRACKING,
text="In upstream review or after a park, `/upstreaming track pr=...` names a pull request of the upstream repository to "
                     "follow, in place of the recorded one if any. One the pipeline cannot write, since its head is not the upstream branch of the contribution "
                     "fork (the maintainers opened it in place of the PR of the pipeline, it comes from another fork or branch, or it is "
                     "the upstream work in progress for which planning parked the request), is "
                     "tracked for accounting only (the rule `track_upstream_pr`): no task is requested, and reviews, CI and head "
                     "changes of the PR are not acted on. Its merge enters `release_wait`, like the merge of a PR the pipeline prepared. "
                     "Its closure without a merge waits for a human, who tracks another PR, resumes once it is open again, parks, or "
                     "abandons. Tracking the PR of the upstream branch of the contribution fork returns to upstream review (the rule "
                     "`track_fork_pr`)."),
            Diagram(
                "Failure case 7: release is missing, incomplete, or waiting for operator action",
                ("release_wait.idle", "release_wait.waiting_human", "released.idle"),
                (("release_wait.idle", "record_release_incomplete"),
                 ("release_wait.idle", "require_release_intervention"),
                 ("release_wait.waiting_human", "resume_release_observation"),
                 ("release_wait.idle", "verify_release")),
                start="release_wait.idle",
                text="Release observation waits without invoking a worker until the evidence satisfies the frozen acceptance contract."),
        ),
    ),
    DiagramSection(
        "Rules that apply in many states",
        "Eight transitions apply in many states. Each is written once as a rule and expanded into the table; each is drawn once here, from a single "
        "node that stands for every state the rule applies in.",
        (
            Diagram(
                "Rule: park by command", ("parked.idle",), (), rule="park_contribution",
                text="Nothing parks from `upstream_review` automatically, and `handoff.waiting_upstream_pr` and `release_wait` cannot be parked."),
            Diagram(
                "Rule: abandon by command", ("closed.idle",), (), rule="abandon",
                text="Every state that can be parked, and `parked.idle` itself: a contribution that is no longer needed ends in one command. "
                     "`handoff.waiting_upstream_pr` and `release_wait` cannot be abandoned."),
            Diagram(
                "Rule: track an upstream PR the pipeline cannot write", (TRACKING,), (), rule="track_upstream_pr",
                text="Every state of upstream review, the states that track a PR already, and `parked.idle`: the PR the command names becomes the "
                     "upstream PR of the contribution, and it is tracked for accounting only, since its head is not the upstream branch "
                     "of the contribution fork."),
            Diagram(
                "Rule: follow the upstream PR of the contribution fork", ("upstream_review.waiting_ci_or_review",), (),
                rule="track_fork_pr",
                text="The same states and the same command, for a PR whose head is the upstream branch of the contribution fork: the "
                     "pipeline can write it, so the contribution follows it in upstream review, from the state that observes it. The "
                     "record holds what upstream review works with; one parked before development does not, and its PR is tracked for "
                     "accounting only."),
            Diagram(
                "Rule: reminders of a pending human step", (), (), rule="record_reminder",
                text="The rule covers the `gate`, `human_wait`, and `locked` kinds. In `handoff.waiting_upstream_pr` the reminder text carries the "
                     "package link."),
            Diagram(
                "Rule: the tracking issue is deleted", ("closed.idle",), (), rule="withdraw_deleted_issue",
                text="Every non-terminal state, `handoff.waiting_upstream_pr` included."),
            Diagram("Rule: late Results", (), (), rule="record_late_effect"),
            Diagram(
                "Rule: the upstream base branch cannot be read", (), (), rule="record_source_unavailable",
                text="A read that fails without a definitive answer charges `github_failures` and keeps the state, at most once per spacing slot; "
                     "its exhaustion takes `exhaust_github_failures`, which names the repository when most failed reads could not read the "
                     "repository itself, drawn with the human waits."),
        ),
    ),
)

# Short node ids used when drawing states (``phase_activity`` otherwise).
DIAGRAM_PHASE_IDS = {"upstream_review": "upstream"}


# --------------------------------------------------------------------------
# Consistency check of the tables, run in CI as ``scripts/check-lifecycle.py``.

# The revision rule. A transition bumps the revision when it is a resume,
# when it starts a generation or a fresh task, when it changes a field
# that defines the requested or approved work, or when a Result is rejected
# and the same kind of a task is due again. No other transition bumps it.
# Setting a field in ``REVISION_SET_FIELDS`` or clearing one in
# ``REVISION_CLEAR_FIELDS`` changes the requested or approved work; so does
# a recorded head (``REVISION_OBSERVED_FIELDS`` set by an observation, or by
# a Result that read the head back), and so does a command that names the
# upstream PR upstream review works on (``track_fork_pr``).
REVISION_SET_FIELDS = ("scope_paths", "pending_feedback_evidence_ids", "refresh")
REVISION_CLEAR_FIELDS = ("scope_paths", "plan_evidence_id", "handoff_request",
                         "handoff_approval", "clean_head_sha")
REVISION_OBSERVED_FIELDS = ("fork.head_sha", "upstream_pr.head_sha")
_REVISION_GUARDS = (EXACT_REVISION, ANY_REVISION)

# The exits of the locked upstream-PR wait.
LOCKED_EXITS = {"handoff.waiting_upstream_pr": ("verify_upstream_pr", "retract_submission",
                                                "refresh_planning",
                                                "withdraw_deleted_issue")}
# Phases from which only a command may end the generation.
NO_AUTOMATIC_PARK = ("upstream_review",)
# Every submission passes, from the gate to the locked upstream-PR wait, the
# one state `handoff.preparing`, whose steps are ordered by what the record
# holds (``submission_step``): the rewrite task is due and runs (it reviews
# its own series), the upstream branch is built from its series, CI runs on
# its head, and the package is posted. It is the one state of the handoff
# phase that writes the fork: the controller writes the upstream branch
# there. The rewrite's Result keeps the state, or returns to development
# with the reasons as pending feedback.
SUBMISSION_GATE = "handoff.awaiting_submission"
SUBMISSION_STEPS = (SUBMISSION_PREPARING, "handoff.waiting_upstream_pr")
# The state of the rewrite task, and where a Result of it that passes leads.
SUBMISSION_REWRITE = SUBMISSION_PREPARING
SUBMISSION_TASK = {SUBMISSION_REWRITE: SUBMISSION_PREPARING}
UPSTREAM_BRANCH_WRITER = SUBMISSION_PREPARING
# The row of each step that records it done, in the order of the steps, and
# the field (or the state) that records it.
SUBMISSION_STEP_ROWS = (
    ("accept_submission_rewrite", "submission_rewrite_id"),
    ("confirm_clean_head", "clean_head_sha"),
    ("accept_clean_head_ci", "clean_head_ci_evidence_id"),
    ("confirm_submission_package", "handoff_request"),
)
# The one resume that clears pending feedback: a human answered it.
FEEDBACK_ANSWERED_BY = ("resume_upstream_review",)


def _field_name(entry: str) -> str:
    return entry.split("=", 1)[0]


def _reachable(start: str, step) -> set[str]:
    seen, todo = {start}, [start]
    while todo:
        for nxt in step(todo.pop()):
            if nxt not in seen:
                seen.add(nxt)
                todo.append(nxt)
    return seen


# Tick transitions that end a human wait the way its resume does, once the
# controller has observed that the cause is gone. The checks hold them to the
# rules of a resume.
AUTOMATIC_RESUMES = frozenset({"resume_renamed_base", "resume_upstream_read"})
# Observations that end a human wait the way its resume does: an authorized
# review of the development PR answers a wait for interrupted or missing CI.
# The checks hold them to the rules of a resume.
OBSERVED_RESUMES = frozenset({("development.waiting_human", "record_actionable_review")})


def resumes_wait(edge: Edge) -> bool:
    """Whether ``edge`` is the resume of a human wait, posted or automatic."""
    return (edge.transition.command == RESUME or edge.verb in AUTOMATIC_RESUMES
            or (edge.source, edge.verb) in OBSERVED_RESUMES)


def must_bump(edge: Edge) -> bool:
    """Whether the revision rule requires ``edge`` to bump the revision."""
    t, e = edge.transition, edge.transition.effects
    sets = {_field_name(f) for f in e.sets}
    clears = {_field_name(f) for f in e.clears}
    if resumes_wait(edge) or e.generation == "bump" or e.task == "reallocate":
        return True
    if sets & set(REVISION_SET_FIELDS) or clears & set(REVISION_CLEAR_FIELDS):
        return True
    if t.trigger in (Trigger.OBSERVATION, Trigger.RESULT) and sets & set(REVISION_OBSERVED_FIELDS):
        return True
    if t.trigger == Trigger.COMMAND and "upstream_pr" in sets and state_phase(edge.target) == "upstream_review":
        return True
    target = LIFECYCLE.get(edge.target)
    return bool(t.trigger == Trigger.RESULT and e.task == "clear" and edge.target != edge.source
                and target is not None and target.kind == "auto_wait" and target.launches)


def _check_transition(where: str, t: Transition, problems: list[str], *,
                      command_prefix: str = "/upstreaming ",
                      command_guards: tuple[str, ...] = _REVISION_GUARDS) -> None:
    if not isinstance(t.trigger, Trigger):
        problems.append(f"{where}: trigger {t.trigger!r} is not a Trigger")
    if not t.guard:
        problems.append(f"{where}: empty guard; write ({ALWAYS!r},) for an unconditional transition")
    elif ALWAYS in t.guard and len(t.guard) > 1:
        problems.append(f"{where}: {ALWAYS!r} combined with other conditions")
    if any(not g.strip() for g in t.guard):
        problems.append(f"{where}: blank guard condition")
    if t.trigger == Trigger.COMMAND:
        if not (t.command or "").startswith(command_prefix):
            problems.append(f"{where}: command trigger without an `/upstreaming` command")
        if not any(g in command_guards for g in t.guard):
            problems.append(f"{where}: command guard names none of "
                            + ", ".join(repr(g) for g in command_guards))
    elif t.command:
        problems.append(f"{where}: command {t.command!r} on a {t.trigger} trigger")
    e = t.effects
    if e.generation == "bump" and (e.revision != "bump" or e.task != "clear"):
        problems.append(f"{where}: a generation bump must bump the revision and clear a task")
    if e.task == "allocate" and NOT_PAUSED not in t.guard:
        problems.append(f"{where}: allocates a task without the guard {NOT_PAUSED!r}")
    guard_text = "; ".join(t.guard)
    for name in t.charges:
        if name not in BUDGETS:
            problems.append(f"{where}: charges unknown budget {name!r}")
        elif name not in guard_text and not (name == "failed_tasks"
                                             and t.trigger == Trigger.RESULT):
            # A row that folds the Result of a task counts the task whatever
            # the count is: the limit is read where the next task is due.
            problems.append(f"{where}: charges {name!r} but its guard does not mention it")


def _check_graph(name: str, table: dict, initial: str, is_end, problems: list[str]) -> bool:
    """Structure of one table: targets, end states, reachability, and one
    target per verb. Returns False when targets are missing."""
    label = f"{name} " if name else ""
    if initial not in table:
        problems.append(f"{label}initial state {initial!r} is not a table state")
        return False
    ends = {k for k in table if is_end(k)}
    if not ends:
        problems.append(f"{label}no state is marked as an end state")
    ok = True
    for key, state in table.items():
        targets: dict[str, list[str]] = {}
        for verb, to in state.transitions:
            if not verb:
                problems.append(f"{label}{key}: transition with an empty verb")
            if to != SELF and to not in table:
                problems.append(f"{label}{key} --{verb}--> {to}: target is not a table state")
                ok = False
            targets.setdefault(verb, []).append(resolve_target(key, to))
        for verb, to in targets.items():
            if len(to) > 1:
                problems.append(f"{label}{key} --{verb}-->: the verb leads to {len(to)} targets "
                                f"({', '.join(to)}); a verb from a state must lead to one target")
        leaving = [v for v, to in state.transitions if resolve_target(key, to) != key]
        if key in ends and leaving:
            problems.append(f"{label}{key}: end state has outgoing transitions")
        if key not in ends and not leaving:
            problems.append(f"{label}{key}: not an end state but no transition leaves it")
    if not ok:
        return False
    successors: dict[str, set[str]] = {k: set() for k in table}
    predecessors: dict[str, set[str]] = {k: set() for k in table}
    for e in table_edges(table):
        successors[e.source].add(e.target)
        predecessors[e.target].add(e.source)
    reached = _reachable(initial, successors.__getitem__)
    for key in table:
        if key not in reached:
            kind = "end state" if key in ends else "state"
            problems.append(f"{label}{key}: {kind} is not reachable from {initial}")
    can_end: set[str] = set()
    for end in ends:
        can_end |= _reachable(end, predecessors.__getitem__)
    for key in table:
        if key not in can_end:
            problems.append(f"{label}{key}: no end state is reachable from this state")
    return True


def _check_states(problems: list[str]) -> None:
    for key, state in LIFECYCLE.items():
        phase, _, activity = key.partition(".")
        if not phase or not activity or "." in activity:
            problems.append(f"{key}: state key is not phase.activity")
        if state.kind == "terminal" and (state.launches or state.writes):
            problems.append(f"{key}: end state launches or writes")
        if state.kind in ("locked", "human_wait", "generation_end") and (state.launches or state.writes):
            problems.append(f"{key}: {state.kind} state launches or writes")
        if state.kind == "human_wait" and not any(
                t.command == RESUME for t in state.transitions.values()):
            problems.append(f"{key}: {state.kind} state has no `{RESUME}` exit")
        if state.kind == "generation_end" and not any(
                t.command == REFRESH for t in state.transitions.values()):
            problems.append(f"{key}: {state.kind} state has no `{REFRESH}` exit")
        if state.kind == "generation_end" and any(
                t.command == RESUME for t in state.transitions.values()):
            problems.append(f"{key}: {state.kind} state has a `{RESUME}` row; a clean "
                            f"restart is requested with `{REFRESH}`")
        if state.kind == "gate" and not any(
                t.trigger == Trigger.COMMAND for t in state.transitions.values()):
            problems.append(f"{key}: gate state has no command exit")
        for e in state_edges(key):
            where = f"{key} --{e.verb}--> {e.target}"
            _check_transition(where, e.transition, problems)
            effects = e.transition.effects
            if effects.task == "allocate" and not state.launches:
                problems.append(f"{where}: allocates a task from a state that does not launch")
            if effects.task in ("allocate", "reallocate") and "task_total" not in e.transition.charges \
                    and PIPELINE_FAILURE not in e.transition.guard:
                problems.append(f"{where}: allocates a task without charging 'task_total'")
            if must_bump(e) and effects.revision != "bump":
                problems.append(f"{where}: the revision rule requires a revision bump")
            if not must_bump(e) and effects.revision == "bump":
                problems.append(f"{where}: bumps the revision although the revision rule "
                                "does not require it")
            target = LIFECYCLE[e.target]
            entering = e.target != key
            sets = {_field_name(f).split(".", 1)[0] for f in effects.sets}
            if entering and target.kind == "human_wait" and state.kind != "human_wait" \
                    and "pending_human_action" not in sets:
                problems.append(f"{where}: enters a human wait without setting pending_human_action")
            if entering and target.kind == "generation_end":
                if not {"parked_reason", "previous_phase"} <= sets:
                    problems.append(f"{where}: ends the generation without parked_reason and "
                                    "previous_phase")
                if state_phase(key) in NO_AUTOMATIC_PARK and e.transition.trigger != Trigger.COMMAND:
                    problems.append(f"{where}: ends the generation from {state_phase(key)} "
                                    "without a command")
    for key, verbs in LOCKED_EXITS.items():
        state = LIFECYCLE.get(key)
        if state is None or state.kind != "locked":
            problems.append(f"{key}: LOCKED_EXITS names a state that is not locked")
            continue
        exits = [e.verb for e in state_edges(key) if e.target != key]
        if sorted(exits) != sorted(verbs):
            problems.append(f"{key}: exits {sorted(exits)} differ from the {len(verbs)} "
                            f"allowed exits {sorted(verbs)}")
        guards = {e.transition.guard for e in state_edges(key)
                  if e.target != key and e.transition.trigger == Trigger.COMMAND}
        if len(guards) > 1:
            problems.append(f"{key}: the command exits of a locked state must share one guard")
    for key, state in LIFECYCLE.items():
        if state.kind == "locked" and key not in LOCKED_EXITS:
            problems.append(f"{key}: locked state without LOCKED_EXITS")


def _check_rules(problems: list[str]) -> None:
    for verb, rule in RULES.items():
        where = f"rule {verb}"
        if rule.target != SELF and rule.target not in LIFECYCLE:
            problems.append(f"{where}: target {rule.target!r} is not a table state")
            continue
        _check_transition(where, rule.transition, problems)
        if not rule.applies.strip():
            problems.append(f"{where}: no description of where it applies")
        expected = set(rule_states(verb))
        if not expected:
            problems.append(f"{where}: applies in no state")
        rows = {e.source for e in table_edges() if is_rule_row(e)
                and e.target == resolve_target(e.source, rule.target) and e.verb == verb}
        for key in sorted(expected - rows):
            problems.append(f"{where}: applies in {key} but the table has no such row")
        for key in sorted(rows - expected):
            problems.append(f"{where}: the table has a row in {key} where the rule does not apply")
    # Reminders: every state that waits for a human command is reminded.
    reminder = RULES.get("record_reminder")
    if reminder is None or set(reminder.kinds) != set(REMINDER_KINDS) or reminder.states \
            or reminder.exclude or reminder.target != SELF:
        problems.append("rule record_reminder: must apply in every gate, human_wait, and locked "
                        "state and keep the state")
    for key, state in LIFECYCLE.items():
        if state.kind in REMINDER_KINDS and not any(
                v == "record_reminder" for v, _to in state.transitions):
            problems.append(f"{key}: {state.kind} state without record_reminder")
    for e in table_edges():
        if e.verb != "record_reminder":
            continue
        if REMINDER_KEY not in "; ".join(e.transition.guard):
            problems.append(f"{e.source} --record_reminder-->: guard does not read {REMINDER_KEY}")
        if not is_rule_row(e):
            problems.append(f"{e.source} --record_reminder-->: a reminder row beside the rule")
    # Late Results: recorded in every state, never changing it.
    late = RULES.get("record_late_effect")
    if late is None or late.target != SELF or late.kinds or late.states or late.exclude \
            or late.transition.effects != Effects():
        problems.append("rule record_late_effect: must apply in every state, keep the state, "
                        "and have no effects")
    # Park: one command rule; nothing else is a command into the generation end.
    park = RULES.get("park_contribution")
    if park is None or park.transition.command != PARK:
        problems.append(f"rule park_contribution: must be the `{PARK}` command")


def stop_transitions():
    """Yield ``(where, transition)`` for every stop: a transition that sets a
    flag, or that enters a state in which the generation has ended."""
    for name, flag in FLAGS.items():
        for verb, t in flag.set_by.items():
            yield f"flag {name} {verb}", t
    for e in table_edges():
        if e.source != e.target and LIFECYCLE[e.target].kind in STOP_KINDS:
            yield f"{e.source} --{e.verb}-->", e.transition


def _is_patch_task(edge: Edge) -> bool:
    """Whether ``edge`` allocates a task that writes the fork. The rewrite
    task of `handoff.preparing` writes nothing: the controller writes the
    upstream branch there."""
    return edge.transition.effects.task == "allocate" and LIFECYCLE[edge.source].writes \
        and edge.source != SUBMISSION_PREPARING


def _check_feedback(problems: list[str]) -> None:
    """Pending feedback: a task request carries the ids present at
    allocation, an accepted pushed Result or one that answered every question
    clears exactly those, and nothing else
    clears pending feedback but the resume after a human answered it. A task
    that carries feedback is never answered by a CI rerun."""
    field = QUALIFIED_CLEARS[CARRIED_FEEDBACK][0]
    for e in table_edges():
        where = f"{e.source} --{e.verb}--> {e.target}"
        t, effects = e.transition, e.transition.effects
        carries = TASK_FEEDBACK in effects.sets
        if carries != _is_patch_task(e):
            problems.append(f"{where}: exactly the rows that allocate patch or revision task "
                            f"set {TASK_FEEDBACK}")
        published = t.trigger == Trigger.RESULT and e.verb in FEEDBACK_ANSWERING_VERBS
        if published != (CARRIED_FEEDBACK in effects.clears):
            problems.append(f"{where}: exactly the rows that accept a pushed Result or answers "
                            f"to the feedback clear the {CARRIED_FEEDBACK}")
        if field in effects.clears and e.verb not in FEEDBACK_ANSWERED_BY:
            problems.append(f"{where}: clears {field}; only an accepted pushed Result "
                            f"clears the feedback its task carried, and {_one_of(FEEDBACK_ANSWERED_BY)} "
                            "clears feedback a human answered")
        if "test_reruns" in t.charges and t.trigger == Trigger.RESULT:
            if TASK_WITHOUT_FEEDBACK not in t.guard:
                problems.append(f"{where}: a CI rerun without the guard {TASK_WITHOUT_FEEDBACK!r}")
            if not any("the task carries feedback" in g for x in state_edges(e.source)
                       if x.verb in BUDGETS["test_reruns"].exhaustion_verbs
                       for g in x.transition.guard):
                problems.append(f"{where}: no row of {e.source} takes the same outcome of a task "
                                "that carries feedback")
    for entry, (name, meaning) in QUALIFIED_CLEARS.items():
        if not entry.endswith(f" {name}") or not meaning.strip():
            problems.append(f"qualified clear {entry!r}: must end with its field and state "
                            "what it clears")
        if not any(entry in e.transition.effects.clears for e in table_edges()):
            problems.append(f"qualified clear {entry!r}: no transition uses it")
    # A nomination blocked by unmet series requirements always has an
    # observation row that records them as pending feedback and makes a task
    # carrying that feedback due, so passing CI never strands them.
    for state in sorted({e.source for e in table_edges()
                         if SERIES_REQUIREMENTS_MET in e.transition.guard}):
        if not any(FEEDBACK_OR_UNMET in x.transition.guard
                   and x.transition.trigger == Trigger.OBSERVATION
                   and "pending_feedback_evidence_ids" in x.transition.effects.sets
                   and LIFECYCLE[x.target].launches
                   and any(_is_patch_task(w) and TASK_FEEDBACK in w.transition.effects.sets
                           for w in state_edges(x.target))
                   for x in state_edges(state)):
            problems.append(f"{state}: blocks a nomination on {SERIES_REQUIREMENTS_MET!r} "
                            f"without an observation row guarded by "
                            f"{FEEDBACK_OR_UNMET!r} that records them as pending "
                            "feedback and makes a task carrying it due")
    # A nomination blocked by pending feedback always has a row that makes
    # a task carrying that feedback due, so passing CI never strands it.
    for state in sorted({e.source for e in table_edges()
                         if NO_PENDING_FEEDBACK in e.transition.guard}):
        if not any(FEEDBACK_OR_UNMET in x.transition.guard
                   and x.transition.trigger == Trigger.OBSERVATION
                   and LIFECYCLE[x.target].launches
                   and any(_is_patch_task(w) and TASK_FEEDBACK in w.transition.effects.sets
                           for w in state_edges(x.target))
                   for x in state_edges(state)):
            problems.append(f"{state}: blocks a nomination on {NO_PENDING_FEEDBACK!r} without an "
                            f"observation row guarded by {FEEDBACK_OR_UNMET!r} that makes a task "
                            "carrying the feedback due")


# The guards of `request_patch`: write admission and the guards every task
# allocation of development shares; no proposal or scope admission.
REQUEST_PATCH_GUARDS = frozenset({NO_FAILING_JOB, "write admission",                                   FAILED_TASKS_REMAINS, TASK_TOTAL_REMAINS,
                                  NOT_PAUSED, UPSTREAM_BOUND, NO_DEVELOPMENT_PR_DUE})
CONTROLLED_REF = "the upstream PR head is the controlled fork ref"
PASSED_CI_GUARD = "every required CI job executed and passed on the exact head"


def _check_settled_rows(problems: list[str]) -> None:
    """Rows whose shape a settled decision fixes beyond the general rules:
    review feedback is recorded as pending feedback and never as CI
    evidence; a CI failure at the gate or on the clean head records its
    evidence and no feedback and leaves the handoff;
    an explanation keeps the CI evidence; a feedback-only upstream revision
    charges no `failed_tasks` and keeps the controlled-ref guard; the first
    patch is admitted by write admission only."""
    def row(state: str, verb: str) -> Transition | None:
        try:
            return find_edge(state, verb).transition
        except KeyError:
            problems.append(f"{state}: the settled row {verb} is missing")
            return None

    def touched(t: Transition) -> set[str]:
        return {_field_name(x) for x in t.effects.sets} | set(t.effects.clears)

    gate = "handoff.awaiting_submission"
    # A recorded review or explanation fences its comments: the row sets the
    # processed ids, so the same comments are not read again.
    for state in (gate, "development.waiting_ci", "development.fix_needed",
                  "development.waiting_human", "upstream_review.waiting_ci_or_review"):
        for verb in ("record_actionable_review", "record_explanation"):
            # Every comment on the development PR is feedback: only the
            # upstream PR records an explanation.
            if verb == "record_explanation" and state != "upstream_review.waiting_ci_or_review":
                continue
            t = row(state, verb)
            if t is not None and not set(_PROCESSED_IDS) <= {
                    _field_name(x) for x in t.effects.sets}:
                problems.append(f"{state} --{verb}-->: a recorded {verb.split('_')[-1]} "
                                f"fences its comments; the row sets {', '.join(_PROCESSED_IDS)}")
    for state in (gate, "development.waiting_ci", "development.fix_needed",
                  "development.waiting_human"):
        t = row(state, "record_actionable_review")
        where = f"{state} --record_actionable_review-->"
        if t is None:
            continue
        if "pending_feedback_evidence_ids" not in {_field_name(x) for x in t.effects.sets}:
            problems.append(f"{where}: an actionable review is recorded as "
                            "pending_feedback_evidence_ids")
        if "last_ci_evidence_id" in touched(t):
            problems.append(f"{where}: review feedback is never CI evidence; the row keeps "
                            "last_ci_evidence_id")
        if state == gate and not set(_LEAVE_HANDOFF) <= set(t.effects.clears):
            problems.append(f"{where}: leaving the gate clears {', '.join(_LEAVE_HANDOFF)}")
    # A return from the preparation records the failing evidence of a CI
    # failure on the clean head; the caller gives the recorded evidence back
    # for a return without a CI verdict, which keeps it.
    for state in (gate, SUBMISSION_PREPARING):
        t = row(state, "return_for_repair")
        if t is None:
            continue
        where = f"{state} --return_for_repair-->"
        sets = {_field_name(x) for x in t.effects.sets}
        if "last_ci_evidence_id" not in sets:
            problems.append(f"{where}: a CI failure records its evidence in "
                            "last_ci_evidence_id")
        if "pending_feedback_evidence_ids" in sets:
            problems.append(f"{where}: a CI failure records no pending feedback")
        if not set(_LEAVE_HANDOFF) <= set(t.effects.clears):
            problems.append(f"{where}: leaving the handoff clears {', '.join(_LEAVE_HANDOFF)}")
        if t.effects.revision != "bump":
            problems.append(f"{where}: a return to development bumps the revision")
    t = row("development.agent_running", "answer_feedback")
    if t is not None:
        where = "development.agent_running --answer_feedback-->"
        if CARRIED_FEEDBACK not in t.effects.clears:
            problems.append(f"{where}: an answered task clears the feedback it carried")
        if t.charges or {"last_ci_evidence_id", "fork.head_sha"} & touched(t) \
                or t.effects.revision != "keep":
            problems.append(f"{where}: an answer charges nothing and keeps the head, the "
                            "revision and the CI evidence")
    t = row("upstream_review.fix_needed", "request_review_revision")
    if t is not None:
        where = "upstream_review.fix_needed --request_review_revision-->"
        if "failed_tasks" in t.charges:
            problems.append(f"{where}: a revision driven by review feedback charges no "
                            "failed_tasks")
        if CONTROLLED_REF not in t.guard:
            problems.append(f"{where}: requires {CONTROLLED_REF!r}")
    t = row("development.fix_needed", "request_patch")
    if t is not None and set(t.guard) - REQUEST_PATCH_GUARDS:
        extra = ", ".join(sorted(set(t.guard) - REQUEST_PATCH_GUARDS))
        problems.append(f"development.fix_needed --request_patch-->: a patch task is admitted by "
                        f"write admission only, not by {extra}")


def _check_reruns(problems: list[str]) -> None:
    """The rerun count is kept for the current head: exactly the rows that
    record a new head start it again."""
    for e in table_edges():
        if (RERUNS in e.transition.effects.sets) != (e.verb in RERUN_RESTART_VERBS):
            problems.append(f"{e.source} --{e.verb}--> {e.target}: exactly the rows of "
                            f"{_one_of(RERUN_RESTART_VERBS)} set {RERUNS}")
    verbs = {e.verb for e in table_edges()}
    for verb in RERUN_RESTART_VERBS:
        if verb not in verbs:
            problems.append(f"{RERUNS}: {verb} is not a table verb")
    budget = BUDGETS.get("test_reruns")
    if budget is None or f"`{RERUNS}." not in budget.counter:
        problems.append(f"budget test_reruns: its counter is not a field of {RERUNS}")


def _check_patch_task(problems: list[str]) -> None:
    """Patch and a revision task is requested only where a task is due on an
    existing fork, under write admission; each request states whether a
    failing CI job is recorded for the head, charges ``task_total`` only, and
    requires that ``failed_tasks`` remains. The patch scope is checked at
    admission."""
    for e in table_edges():
        if not _is_patch_task(e):
            continue
        where = f"{e.source} --{e.verb}--> {e.target}"
        guard = e.transition.guard
        source = LIFECYCLE[e.source]
        if not (source.kind == "auto_wait" and source.launches and e.source.endswith(".fix_needed")):
            problems.append(f"{where}: a patch task is requested only from a fix_needed state")
        if state_phase(e.source) == "development" and "write admission" not in guard:
            problems.append(f"{where}: a patch task without the guard 'write admission'")
        if (FAILING_JOB in guard) == (NO_FAILING_JOB in guard):
            problems.append(f"{where}: a request states exactly one of {FAILING_JOB!r} and "
                            f"{NO_FAILING_JOB!r}")
        if "failed_tasks" in e.transition.charges:
            problems.append(f"{where}: a request charges no failed_tasks; a task is counted "
                            "when it ends")
    for e in table_edges():
        # The rewrite task is the exception: a submission starts after tests
        # passed, which starts `failed_tasks` again, a rejected rewrite
        # returns to development, and a run without a usable Result is ended
        # by `exhaust_failed_tasks` of the requested task.
        if e.transition.effects.task == "allocate" and e.source != SUBMISSION_PREPARING \
                and FAILED_TASKS_REMAINS not in e.transition.guard:
            problems.append(f"{e.source} --{e.verb}--> {e.target}: requests a task without "
                            f"the guard {FAILED_TASKS_REMAINS!r}")
    for e in table_edges():
        if any("proposal" in g and "admission" in g for g in e.transition.guard):
            problems.append(f"{e.source} --{e.verb}-->: a proposal admission guard; no patch is "
                            "proposed before the fork exists")
        if e.verb == "admit_development" \
                and PATCH_SCOPE_COMPLETE not in e.transition.guard:
            problems.append(f"{e.source} --{e.verb}-->: without the guard "
                            f"{PATCH_SCOPE_COMPLETE!r}")
        if e.verb == "admit_development" \
                and "scope_coverage_complete" not in e.transition.effects.sets:
            problems.append(f"{e.source} --{e.verb}-->: does not set scope_coverage_complete")
    if not any(e.verb == "admit_development" for e in table_edges()):
        problems.append("admit_development: missing")
    # Planning does not start without the fork: the one row that leaves the
    # request for planning records it, and every state of planning, and so
    # every state after it, requires it.
    first = [e for e in table_edges() if state_phase(e.source) == state_phase(INITIAL_STATE)
             and state_phase(e.target) not in (state_phase(INITIAL_STATE),
                                               "parked", "closed")]
    if [(e.verb, e.target) for e in first] != [("provision_fork", "planning.idle")] \
            or "fork" not in first[0].transition.effects.sets \
            or FORK_READ_BACK not in first[0].transition.guard:
        problems.append(f"{INITIAL_STATE} is left for planning only by provision_fork, which "
                        "records the fork the controller created and read back")
    for key, state in LIFECYCLE.items():
        if state_phase(key) in ("planning", "development", "handoff", "upstream_review") \
                and "fork" not in state.requires:
            problems.append(f"{key}: a state from planning on requires the fork")


def _check_submission(problems: list[str]) -> None:
    """Every submission passes `handoff.preparing`, whose steps are the
    rewrite (which reviews its own series), the build of the upstream branch,
    CI on its head, and the package, in that order: every row of the state
    carries the guard of its step, each step has the row that records it
    done, and that row is guarded by the step before it being done. A failed
    rewrite returns to development with its reasons and posts nothing; the
    one handoff state that writes the fork is `handoff.preparing`; and every
    row that returns a submission to development or to planning clears the
    recorded steps, so the next submission starts at the rewrite."""
    missing = [k for k in (SUBMISSION_GATE, *SUBMISSION_STEPS) if k not in LIFECYCLE]
    if missing:
        problems.append(f"submission: {missing} are not table states")
        return
    successors: dict[str, set[str]] = {k: set() for k in LIFECYCLE}
    for e in table_edges():
        successors[e.source].add(e.target)

    # Paths through a human wait leave it only by a resume that admits the
    # pending action it was entered with.
    def step_from(node: tuple[str, str | None], skip: str) -> set[tuple[str, str | None]]:
        key, pending = node
        out = set()
        for e in state_edges(key):
            if e.target == skip or e.target == key:
                continue
            if pending is not None and e.transition.command == RESUME \
                    and not _admits(e.transition, pending):
                continue
            kinds = [f.partition("=")[2] for f in e.transition.effects.sets
                     if f.startswith("pending_human_action=")]
            entering = LIFECYCLE[e.target].kind == "human_wait"
            out.add((e.target, (kinds[0] if kinds else "") if entering else None))
        return out

    final = SUBMISSION_STEPS[-1]
    for step in SUBMISSION_STEPS[:-1]:
        reached = _reachable((SUBMISSION_GATE, None), lambda n, step=step: step_from(n, step))
        if any(key == final for key, _pending in reached):
            problems.append(f"submission: {final} is reachable from {SUBMISSION_GATE} without "
                            f"{step}")
    for earlier, later in zip(SUBMISSION_STEPS, SUBMISSION_STEPS[1:]):
        if later not in successors[earlier]:
            problems.append(f"submission: no row leads from {earlier} to {later}")
    order = list(SUBMISSION_STEP_ORDER)
    for e in state_edges(SUBMISSION_PREPARING):
        where = f"{e.source} --{e.verb}--> {e.target}"
        steps = [SUBMISSION_STEP_GUARDS[g] for g in e.transition.guard
                 if g in SUBMISSION_STEP_GUARDS]
        if is_rule_row(e) or e.transition.trigger == Trigger.COMMAND:
            continue
        if e.verb == "return_for_repair":
            # Taken by every step after the rewrite.
            if REWRITE_ACCEPTED not in e.transition.guard:
                problems.append(f"{where}: requires {REWRITE_ACCEPTED!r}")
            continue
        if e.verb == "exhaust_github_failures":
            # One row for the failed reads and calls of every step.
            continue
        if len(steps) != 1:
            problems.append(f"{where}: a row of {SUBMISSION_PREPARING} carries the guard of "
                            "exactly one step")
    for e in table_edges():
        if e.source != SUBMISSION_PREPARING and any(
                g in SUBMISSION_STEP_GUARDS or g == REWRITE_ACCEPTED for g in e.transition.guard):
            problems.append(f"{e.source} --{e.verb}--> {e.target}: a step guard outside "
                            f"{SUBMISSION_PREPARING}")
    for (verb, recorded), step in zip(SUBMISSION_STEP_ROWS, order):
        try:
            e = find_edge(SUBMISSION_PREPARING, verb)
        except KeyError:
            problems.append(f"submission: the row {verb} of the step {step} is missing")
            continue
        steps = [SUBMISSION_STEP_GUARDS[g] for g in e.transition.guard
                 if g in SUBMISSION_STEP_GUARDS]
        if steps != [step]:
            problems.append(f"submission: {verb} is not guarded by the step {step}")
        if recorded not in {_field_name(f) for f in e.transition.effects.sets}:
            problems.append(f"submission: {verb} does not record its step in {recorded}")
        last = step == order[-1]
        if last != (e.target != SUBMISSION_PREPARING) or (last and e.target != final):
            problems.append(f"submission: {verb} keeps the state unless it is the last step, "
                            f"which leads to {final}")
    for e in table_edges():
        # The gate holds no step yet: `submit_upstream` starts them.
        if state_phase(e.source) in ("handoff", "upstream_review") \
                and e.source != SUBMISSION_GATE \
                and state_phase(e.target) in ("queued", "planning", "development") \
                and not set(SUBMISSION_PROGRESS) <= set(e.transition.effects.clears):
            problems.append(f"{e.source} --{e.verb}--> {e.target}: returns a submission without "
                            f"clearing {', '.join(SUBMISSION_PROGRESS)}")
    writers = [k for k, st in LIFECYCLE.items() if state_phase(k) == "handoff" and st.writes]
    if writers != [UPSTREAM_BRANCH_WRITER]:
        problems.append(f"submission: the handoff states that write the fork are {writers}, not "
                        f"only {UPSTREAM_BRANCH_WRITER}")
    for work_state, passed in SUBMISSION_TASK.items():
        for e in state_edges(work_state):
            if e.transition.trigger != Trigger.RESULT or e.target == work_state:
                continue
            sets = {_field_name(f) for f in e.transition.effects.sets}
            if e.target == passed:
                continue
            if e.target != "development.fix_needed" \
                    or "pending_feedback_evidence_ids" not in sets:
                problems.append(f"{e.source} --{e.verb}--> {e.target}: a submission Result "
                                "that does not pass returns to development.fix_needed with its "
                                "reasons as pending feedback")


def _check_exclusive_observations(problems: list[str]) -> None:
    groups = [(key, verbs) for key, verbs in EXCLUSIVE_OBSERVATIONS.items()]
    groups += [(key, pair) for key, pairs in EXCLUSIVE_OBSERVATION_PAIRS.items()
               for pair in pairs]
    for key, verbs in groups:
        try:
            edges = [find_edge(key, verb) for verb in verbs]
        except KeyError as exc:
            problems.append(f"exclusive observations: {exc.args[0]}")
            continue
        for i, a in enumerate(edges):
            if a.transition.trigger != Trigger.OBSERVATION:
                problems.append(f"{key} --{a.verb}-->: is not an observation")
            for b in edges[i + 1:]:
                if not excluded(a.transition, b.transition):
                    problems.append(f"{key}: {a.verb} and {b.verb} can apply together; their "
                                    "guards are not exclusive")


def _check_reminder_policy(policy: dict, problems: list[str]) -> None:
    """The policy key of the reminders is a positive integer."""
    try:
        if int(policy_value(policy, REMINDER_KEY)) <= 0:
            problems.append(f"policy.yaml: {REMINDER_KEY} is not positive")
    except (KeyError, TypeError, ValueError):
        problems.append(f"policy.yaml has no integer {REMINDER_KEY}")


def _check_no_automatic_planning(problems: list[str]) -> None:
    """Planning runs again only by a command: every row that records a
    refresh, or that leads to `queued.idle` from a state after the queued
    phase, is taken by `/upstreaming refresh`. A request in the queued phase
    has no plan yet: its return to `queued.idle` (the resume of the wait for
    its fork) plans nothing again."""
    queued = state_phase(INITIAL_STATE)
    for e in table_edges():
        where = f"{e.source} --{e.verb}--> {e.target}"
        replans = "refresh" in e.transition.effects.sets \
            or (e.target == INITIAL_STATE and state_phase(e.source) != queued)
        if replans and e.transition.command != REFRESH:
            problems.append(f"{where}: planning runs again only by `{REFRESH}`")


def _check_flags(problems: list[str]) -> None:
    for e in table_edges():
        if e.target in TERMINAL_STATES and e.source not in TERMINAL_STATES:
            for name in _FLAG_FIELDS:
                if name not in e.transition.effects.clears:
                    problems.append(f"{e.source} --{e.verb}--> {e.target}: ends the contribution "
                                    f"without clearing {name}")
    # A state that requests its task and keeps the state (`handoff.preparing`)
    # is kept by the stop too: its cleared task is due again there.
    allocated = {e.target for e in table_edges()
                 if e.transition.effects.task == "allocate" and e.target != e.source}
    table_verbs = {e.verb for e in table_edges()}
    for name, f in FLAGS.items():
        if not f.set_by or not f.cleared_by:
            problems.append(f"flag {name}: no set or no clear transition")
        for verb, t in f.transitions():
            where = f"flag {name} {verb}"
            if verb in table_verbs:
                problems.append(f"{where}: is also a table verb")
            _check_transition(where, t, problems)
        for verb, t in f.set_by.items():
            where = f"flag {name} {verb}"
            if f.field not in t.effects.sets:
                problems.append(f"{where}: does not set {f.field}")
            # A human pause may take over the controller's stop; every other
            # setter applies only to a record that is not paused.
            allowed = (NOT_PAUSED, PAUSE_ALLOWED) if t.trigger == Trigger.COMMAND else (NOT_PAUSED,)
            if name == "paused" and not set(allowed) & set(t.guard):
                problems.append(f"{where}: sets the flag without the guard {NOT_PAUSED!r}")
            if t.effects.task != "clear":
                problems.append(f"{where}: setting the flag must clear the requested task")
            if t.effects.revision == "bump":
                problems.append(f"{where}: a stop must not bump the revision")
            reason = [s for s in t.effects.sets if _field_name(s) == f"{f.field}_reason"]
            if not reason:
                problems.append(f"{where}: does not set {f.field}_reason")
            elif t.trigger != Trigger.COMMAND and "=" not in reason[0] \
                    and verb not in CALLER_REASONS:
                problems.append(f"{where}: a stop set by the controller must record its reason")
            by = f"{f.field}_by=" + ("human" if t.trigger == Trigger.COMMAND else "controller")
            if by not in t.effects.sets:
                problems.append(f"{where}: does not set {by}")
            if verb in CALLER_REASONS and (t.trigger == Trigger.COMMAND or (reason and "=" in reason[0])):
                problems.append(f"{where}: a stop whose reason the caller states is set by the "
                                "controller and names no reason in the table")
        for verb in CALLER_REASONS:
            if name == "paused" and verb not in f.set_by:
                problems.append(f"flag {name}: {verb} is not a set verb")
        for verb, t in f.cleared_by.items():
            where = f"flag {name} {verb}"
            if t.trigger != Trigger.COMMAND:
                problems.append(f"{where}: is not command-triggered")
            if f.field not in t.effects.clears:
                problems.append(f"{where}: does not clear {f.field}")
            if t.command == RESUME and t.effects.revision != "bump":
                problems.append(f"{where}: a resume must bump the revision")
            extra = [c for c in t.effects.clears if not c.startswith(f.field)]
            if extra or t.effects.sets:
                problems.append(f"{where}: changes more than the flag: {extra or t.effects.sets}")
        for verb, t in f.variants.items():
            where = f"flag {name} {verb} ({t.trigger})"
            clear = f.cleared_by.get(verb)
            if clear is None:
                problems.append(f"{where}: a variant of no clear transition")
            elif t.trigger == clear.trigger or t.command is not None:
                problems.append(f"{where}: a variant must have another trigger and no command")
            elif t.effects != clear.effects:
                problems.append(f"{where}: a variant must have the effects of {verb}")
        holding = set(allocated)
        if set(f.set_moves) != holding:
            problems.append(f"flag {name}: set_moves {sorted(f.set_moves)} differ from the states "
                            f"that hold a requested task {sorted(holding)}")
        for source, target in f.set_moves.items():
            state = LIFECYCLE.get(target)
            if state is None or state_phase(source) != state_phase(target) or not state.launches \
                    or state.kind != "auto_wait":
                problems.append(f"flag {name}: {source} moves to {target}, which is not a state "
                                "of the same phase in which a task is due")
        if set(f.mask) != set(Trigger):
            problems.append(f"flag {name}: mask does not cover every trigger")


def pending_kinds(state: str) -> set[str]:
    """The pending human actions with which ``state`` is entered; ``""`` for
    an entry that does not name its action."""
    kinds = set()
    for e in table_edges():
        if e.target == state and e.source != state:
            for entry in e.transition.effects.sets:
                name, _, value = entry.partition("=")
                if name == "pending_human_action":
                    kinds.update(value.split("|"))
    return kinds


def _admits(t: Transition, kind: str) -> bool:
    """Whether the pending-action guards of ``t`` allow the action ``kind``."""
    for guard in t.guard:
        if guard in PENDING_GUARDS:
            negated, kinds = PENDING_GUARDS[guard]
            if (kind in kinds) == negated:
                return False
    return True


def _check_human_waits(problems: list[str]) -> None:
    """A human wait always names its pending action: no row into one clears
    it without setting it. The resumes of one human wait are mutually
    exclusive: when a wait has several, each is guarded by the pending
    action, no action satisfies two of them, and every action with which the
    wait is entered satisfies one."""
    for e in table_edges():
        if any(g in PENDING_GUARDS for g in e.transition.guard) and (
                LIFECYCLE[e.source].kind != "human_wait" or not resumes_wait(e)):
            problems.append(f"{e.source} --{e.verb}--> {e.target}: a pending-action guard on a "
                            "transition that is not the resume of a human wait")
        if LIFECYCLE[e.target].kind == "human_wait":
            sets = {_field_name(f) for f in e.transition.effects.sets}
            if "pending_human_action" in {_field_name(f) for f in e.transition.effects.clears} \
                    and "pending_human_action" not in sets:
                problems.append(f"{e.source} --{e.verb}--> {e.target}: clears "
                                "pending_human_action in a human wait without setting it")
    for key, state in LIFECYCLE.items():
        if state.kind != "human_wait":
            continue
        resumes = [e for e in state_edges(key) if e.transition.command == RESUME and not is_rule_row(e)]
        entering = pending_kinds(key)
        guarded: dict[str, tuple[bool, tuple[str, ...]]] = {}
        for e in resumes:
            guards = [PENDING_GUARDS[g] for g in e.transition.guard if g in PENDING_GUARDS]
            if len(guards) > 1 or (len(resumes) > 1 and not guards):
                problems.append(f"{key} --{e.verb}--> {e.target}: one of {len(resumes)} resumes of "
                                "the wait, so exactly one pending-action guard is required")
            elif guards:
                guarded[e.verb] = guards[0]
        if not guarded:
            continue
        positive = [k for negated, kinds in guarded.values() if not negated for k in kinds]
        for kind in sorted(set(positive)):
            if positive.count(kind) > 1:
                problems.append(f"{key}: several resumes apply when pending_human_action is {kind}")
        named = {k for _negated, kinds in guarded.values() for k in kinds}
        for kind in sorted(named - entering):
            problems.append(f"{key}: a resume is guarded by pending_human_action {kind}, with "
                            "which the wait is never entered")
        negative = [kinds for negated, kinds in guarded.values() if negated]
        if len(negative) > 1 or (negative and set(negative[0]) != set(positive)):
            problems.append(f"{key}: the resume for the other pending actions must exclude "
                            "exactly the actions the other resumes name")
        if "" in entering:
            problems.append(f"{key}: entered without naming the pending action although its "
                            "resumes are guarded by it")
        for kind in sorted(entering - {""}):
            if sum(1 for e in resumes if _admits(e.transition, kind)) != 1:
                problems.append(f"{key}: not exactly one resume applies when pending_human_action "
                                f"is {kind}")


def step_guard(t: Transition) -> str | None:
    """The step guard of a row of `handoff.preparing`, or ``None``."""
    return next((g for g in t.guard if g in SUBMISSION_STEP_GUARDS), None)


def excluded(a: Transition, b: Transition) -> bool:
    """Whether the guards of ``a`` and ``b`` cannot hold together, by
    ``EXCLUSIVE_GUARDS``, or because they carry the guards of different
    steps of `handoff.preparing`."""
    if step_guard(a) and step_guard(b) and step_guard(a) != step_guard(b):
        return True
    return any((set(x) <= set(a.guard) and set(y) <= set(b.guard))
               or (set(y) <= set(a.guard) and set(x) <= set(b.guard))
               for x, y in EXCLUSIVE_GUARDS)


def due_task_edges(state: str) -> list[Edge]:
    """The controller transitions of a state in which a task is due: the rows
    of the table, without the expansions of rules and without
    ``exhaust_github_failures``, which is taken for a call or a read that
    failed in the pass, before any task is considered: the controller
    requests no task for the contribution in that pass."""
    return [e for e in state_edges(state)
            if e.transition.trigger == Trigger.TICK and not is_rule_row(e)
            and "github_failures" not in e.transition.exhausts]


def _check_due_task(problems: list[str]) -> None:
    """In a state in which the controller allocates a task, at most one of its
    controller transitions applies: every two of them carry guards that
    ``EXCLUSIVE_GUARDS`` lists as exclusive. Exhaustion of ``task_total``
    is one transition, guarded by nothing else but its step, so that it
    applies whatever the other budgets hold. In `handoff.preparing` the rows
    of a step in which no task is requested are not compared with each
    other: they are the rows of an effect of the controller or of an
    observation, decided by what it read."""
    guards = {g for e in table_edges() for g in e.transition.guard}
    for x, y in EXCLUSIVE_GUARDS:
        for g in (*x, *y):
            if g not in guards:
                problems.append(f"exclusive guards: {g!r} is not the guard of any transition")
    for key, state in LIFECYCLE.items():
        edges = due_task_edges(key)
        if not any(e.transition.effects.task == "allocate" for e in edges):
            continue
        allocating = {step_guard(e.transition) for e in edges
                      if e.transition.effects.task == "allocate"}
        for i, a in enumerate(edges):
            for b in edges[i + 1:]:
                if step_guard(a.transition) == step_guard(b.transition) \
                        and step_guard(a.transition) not in allocating:
                    continue
                if not excluded(a.transition, b.transition):
                    problems.append(f"{key}: {a.verb} and {b.verb} can apply together; their "
                                    "guards are not exclusive")
        for e in edges:
            own = tuple(g for g in e.transition.guard if g not in SUBMISSION_STEP_GUARDS)
            if TASK_TOTAL_EXHAUSTED in e.transition.guard and (
                    e.verb != "exhaust_task_total" or own != (TASK_TOTAL_EXHAUSTED,)
                    or LIFECYCLE[e.target].kind != "human_wait"):
                problems.append(f"{key} --{e.verb}--> {e.target}: exhaustion of task_total where "
                                "a task is due is exhaust_task_total, guarded by nothing else, and "
                                "leads to a human wait")


def _check_task_identity(problems: list[str]) -> None:
    """A task names the verified upstream identity and base: every row that
    allocates a task, or a fresh task for it, requires them."""
    for e in table_edges():
        if e.transition.effects.task in ("allocate", "reallocate") \
                and UPSTREAM_BOUND not in e.transition.guard:
            problems.append(f"{e.source} --{e.verb}--> {e.target}: allocates a task without the "
                            f"guard {UPSTREAM_BOUND!r}")


def exhausted_budgets(edge: Edge) -> list[str]:
    """The budgets whose exhaustion ``edge`` is."""
    return [n for n, b in BUDGETS.items()
            if edge.verb in b.exhaustion_verbs and n in edge.transition.exhausts]


def counters_named(edge: Edge) -> set[str]:
    """The counters an exhaustion may name in ``PENDING_COUNTER``: the one it
    states, or any budget it exhausts when it states none."""
    named = [s for s in edge.transition.effects.sets if _field_name(s) == PENDING_COUNTER]
    if not named:
        return set()
    value = named[0].partition("=")[2]
    return {value} if value else set(exhausted_budgets(edge))


def _check_failed_task_restarts(problems: list[str]) -> None:
    """`failed_tasks` starts again, as an effect of the row, exactly when
    tests pass on a head or a plan or a submission rewrite is accepted
    (``FAILED_TASKS_RESTART_VERBS``), or a review is recorded while CI is
    awaited (``FAILED_TASKS_RESTART_ROWS``). A pushed head does not start it again:
    the row that folds it counts the task, like every row that folds a
    Result of a task that did not end well."""
    verbs = {e.verb for e in table_edges()}
    for verb in FAILED_TASKS_RESTART_VERBS:
        if verb not in verbs:
            problems.append(f"{FAILED_TASKS}: {verb} is not a table verb")
    for e in table_edges():
        where = f"{e.source} --{e.verb}--> {e.target}"
        clears = FAILED_TASKS in e.transition.effects.clears
        if clears != (e.verb in FAILED_TASKS_RESTART_VERBS
                      or (e.source, e.verb) in FAILED_TASKS_RESTART_ROWS):
            problems.append(f"{where}: exactly the rows of {_one_of(FAILED_TASKS_RESTART_VERBS)} "
                            f"and the review rows while CI is awaited clear {FAILED_TASKS}")
        if clears and "failed_tasks" in e.transition.charges:
            problems.append(f"{where}: starts failed_tasks again and charges it")
        if e.verb in (*PUSHED_VERBS, *PUSHED_REJECTED_VERBS) \
                and "failed_tasks" not in e.transition.charges:
            problems.append(f"{where}: a pushed head counts in failed_tasks until its tests "
                            "pass")


def _check_counter_restarts(problems: list[str]) -> None:
    """A resume after a budget was exhausted starts that counter again, with
    no exception: every exhaustion that leads to a human wait names its
    counter in ``PENDING_COUNTER``, and every resume from that wait restarts
    exactly the counters that can be named when it applies. No other
    transition names or restarts a counter."""
    entries: dict[str, list[tuple[set[str], list[str]]]] = {}
    for e in table_edges():
        where = f"{e.source} --{e.verb}--> {e.target}"
        budgets = exhausted_budgets(e)
        named = [s for s in e.transition.effects.sets if _field_name(s) == PENDING_COUNTER]
        counted = bool(budgets) and e.target != e.source \
            and LIFECYCLE[e.target].kind == "human_wait"
        if not counted:
            if named:
                problems.append(f"{where}: sets {PENDING_COUNTER} but is not an exhaustion that "
                                "leads to a human wait")
            continue
        if len(named) != 1:
            problems.append(f"{where}: exhaustion that leads to a human wait without "
                            f"{PENDING_COUNTER}")
            continue
        value = named[0].partition("=")[2]
        if value and value not in budgets:
            problems.append(f"{where}: {PENDING_COUNTER} names {value!r}, which this transition "
                            "does not exhaust")
            continue
        if not value and PENDING_COUNTER not in e.transition.description:
            problems.append(f"{where}: {PENDING_COUNTER} names no counter, so the description "
                            "must state which one it names")
        kinds = [s.partition("=")[2] for s in e.transition.effects.sets
                 if s.startswith("pending_human_action=")]
        choices = kinds[0].split("|") if len(kinds) == 1 else []
        if value and len(choices) > 1:
            # One of several failures of one counter: each pending action
            # names it.
            for kind in choices:
                entries.setdefault(e.target, []).append(({value}, [kind]))
            continue
        if len(choices) > 1 or RECOVERY_EXHAUSTED in e.transition.guard:
            # One of several failures: each pending action names the
            # counters of its own failure (`RECOVERY_FAILURES`).
            for budgets, kind in RECOVERY_FAILURES.values():
                if kind in choices:
                    entries.setdefault(e.target, []).append(
                        (counters_named(e) & set(budgets), [kind]))
            continue
        entries.setdefault(e.target, []).append((counters_named(e), kinds))
    rule_expected: dict[str, set[str]] = {}
    for e in table_edges():
        t = e.transition
        restarts = set(t.effects.restarts)
        where = f"{e.source} --{e.verb}--> {e.target}"
        resume = resumes_wait(e) and LIFECYCLE[e.source].kind == "human_wait"
        if e.verb in RULES:
            if resume:
                rule_expected.setdefault(e.verb, set()).update(
                    n for names, _kinds in entries.get(e.source, ()) for n in names)
            continue
        if not resume:
            if restarts:
                problems.append(f"{where}: only the resume of a human wait starts a counter again")
            continue
        expected = {n for names, kinds in entries.get(e.source, ())
                    if all(_admits(t, k) for k in kinds) for n in names}
        for name in sorted(expected - restarts):
            problems.append(f"{where}: does not start {name!r} again, although an exhaustion of "
                            f"it leads to {e.source} and this resume applies")
        for name in sorted(restarts - expected):
            problems.append(f"{where}: starts {name!r} again, but no exhaustion of it names "
                            f"its counter on the way into {e.source}")
    for verb, rule in RULES.items():
        restarts = set(rule.transition.effects.restarts)
        expected = rule_expected.get(verb, set())
        if restarts and rule.transition.command != RESUME:
            problems.append(f"rule {verb}: only a resume starts a counter again")
        for name in sorted(expected - restarts):
            problems.append(f"rule {verb}: does not start {name!r} again, although it resumes a "
                            "human wait that an exhaustion of it leads to")
        for name in sorted(restarts - expected):
            problems.append(f"rule {verb}: starts {name!r} again, but no exhaustion of it names "
                            "its counter on the way into a human wait the rule resumes")
    for f in FLAGS.values():
        for verb, t in f.transitions():
            if t.effects.restarts:
                problems.append(f"flag {f.field} {verb}: a flag transition starts a counter again")


def _check_budgets(policy: dict, problems: list[str]) -> None:
    edges = list(table_edges())
    charged = {n for e in edges for n in e.transition.charges}
    for name, b in BUDGETS.items():
        try:
            limit = budget_limit(name, policy)
        except (KeyError, TypeError, ValueError):
            problems.append(f"budget {name}: policy.yaml has no integer {b.policy_key}")
            continue
        if limit <= 0:
            problems.append(f"budget {name}: limit {limit} is not positive")
        if name not in charged:
            problems.append(f"budget {name}: no transition charges it")
        for verb in b.exhaustion_verbs:
            if not any(e.verb == verb for e in exhaustion_edges(name)):
                problems.append(f"budget {name}: no transition {verb!r} declares its exhaustion")
        for x in exhaustion_edges(name):
            where = f"{x.source} --{x.verb}--> {x.target}"
            target = LIFECYCLE[x.target]
            same_phase_wait = (target.kind == "human_wait"
                               and state_phase(x.target) == state_phase(x.source))
            if b.infrastructure and not same_phase_wait:
                problems.append(f"{where}: exhaustion of infrastructure budget {name!r} must lead "
                                "to a human wait of the same phase")
            if state_phase(x.source) in NO_AUTOMATIC_PARK and not same_phase_wait:
                problems.append(f"{where}: exhaustion of {name!r} in {state_phase(x.source)} must "
                                "lead to its human wait")
            if name in x.transition.charges and RECOVERY_EXHAUSTED not in x.transition.guard:
                # The row that ends the recovery of a task without a usable
                # Result counts that failure itself.
                problems.append(f"{where}: exhaustion charges {name!r}")
    try:
        if int(policy_value(policy, SOURCE_READS_MINUTES_KEY)) <= 0:
            problems.append(f"budget github_failures: {SOURCE_READS_MINUTES_KEY} is not positive")
    except (KeyError, TypeError, ValueError):
        problems.append(f"budget github_failures: policy.yaml has no integer {SOURCE_READS_MINUTES_KEY}")
    for e in edges:
        for name in e.transition.exhausts:
            if name not in BUDGETS or e.verb not in BUDGETS[name].exhaustion_verbs:
                problems.append(f"{e.source} --{e.verb}--> {e.target}: declares the exhaustion "
                                f"of {name!r}, which does not name {e.verb!r}")
    for e in edges:
        for name in e.transition.charges:
            if name not in BUDGETS:
                continue
            if not [x for x in exhaustion_edges(name) if x.source in (e.source, e.target)]:
                problems.append(f"{e.source} --{e.verb}--> {e.target}: charges {name!r} but no "
                                f"exhaustion transition that declares {name!r} leaves "
                                f"{e.source} or {e.target}")


def _check_diagrams(problems: list[str]) -> None:
    from scripts.state_machine_decisions import (
        DECISIONS,
        FURTHER_CHANGES,
        OPEN_ITEMS,
        SETTLED_OPEN_ITEMS,
    )

    def drawn(title: str, source: str, verb: str) -> tuple[str, str, str] | None:
        try:
            _t, target = resolve_node(source, verb)
        except KeyError as exc:
            problems.append(f"{title}: {source} {verb}: {exc.args[0]}")
            return None
        return source.partition("+")[0], verb, target.partition("+")[0]

    def check_node(title: str, node: str, extra: set[str] = frozenset()) -> None:
        state, _, flag = node.partition("+")
        if state not in LIFECYCLE and node not in extra:
            problems.append(f"{title}: node {node!r} is not a table state")
        if flag and flag not in FLAGS:
            problems.append(f"{title}: unknown flag in {node!r}")

    drawn_states: set[str] = set()
    drawn_edges: set[tuple[str, str, str]] = set()
    drawn_verbs: set[str] = set()
    drawn_rules: list[str] = []
    for section in DIAGRAM_SECTIONS:
        for d in section.diagrams:
            title = f"diagram {d.title or section.title!r}"
            for node in d.nodes:
                check_node(title, node)
            for node in (n for n in (d.start, *d.ends) if n):
                if node not in d.nodes:
                    problems.append(f"{title}: start or end node {node!r} is not drawn")
            drawn_states.update(n.partition("+")[0] for n in d.nodes)
            if d.rule is not None:
                drawn_rules.append(d.rule)
                rule = RULES.get(d.rule)
                if rule is None:
                    problems.append(f"{title}: unknown rule {d.rule!r}")
                elif d.edges or d.nodes != (() if rule.target == SELF else (rule.target,)):
                    problems.append(f"{title}: a rule diagram draws only the rule and its target")
                continue
            if len(set(d.edges)) != len(d.edges):
                problems.append(f"{title}: an edge is drawn twice")
            for source, verb in d.edges:
                if source not in d.nodes:
                    problems.append(f"{title}: edge source {source!r} is not drawn")
                    continue
                edge = drawn(title, source, verb)
                if edge:
                    drawn_edges.add(edge)
                    drawn_verbs.add(verb)
                    _t, target = resolve_node(source, verb)
                    if target not in d.nodes:
                        problems.append(f"{title}: {source} {verb} leads to {target}, not drawn")
    for key in LIFECYCLE:
        if key not in drawn_states:
            problems.append(f"{key}: state appears in no diagram")
    for e in table_edges():
        if not is_rule_row(e) and (e.source, e.verb, e.target) not in drawn_edges:
            problems.append(f"{e.source} --{e.verb}--> {e.target}: transition appears in no diagram")
    for verb in RULES:
        if drawn_rules.count(verb) != 1:
            problems.append(f"rule {verb}: drawn in {drawn_rules.count(verb)} rule diagrams, not one")
    for name, f in FLAGS.items():
        for verb in (*f.set_by, *f.cleared_by):
            if verb not in drawn_verbs:
                problems.append(f"flag {name} {verb}: appears in no diagram")
        if f.set_moves and not any((source, verb, target) in drawn_edges
                                   for source, target in f.set_moves.items() for verb in f.set_by):
            problems.append(f"flag {name}: no move out of a state with a requested task is drawn")

    for d in (*DECISIONS, *FURTHER_CHANGES, *SETTLED_OPEN_ITEMS, *OPEN_ITEMS):
        title = f"decision {d.title!r}"
        candidate_nodes = {n for c in d.candidates for n in (c.source, c.target)}
        for node in d.nodes:
            check_node(title, node, candidate_nodes)
        if len(set(d.edges)) != len(d.edges):
            problems.append(f"{title}: an edge is drawn twice")
        for source, verb in d.edges:
            if source not in d.nodes:
                problems.append(f"{title}: edge source {source!r} is not drawn")
            elif source.partition("+")[0] in LIFECYCLE and drawn(title, source, verb):
                _t, target = resolve_node(source, verb)
                if target not in d.nodes:
                    problems.append(f"{title}: {source} {verb} leads to {target}, not drawn")
        for edge in d.highlighted:
            if edge not in d.edges:
                problems.append(f"{title}: highlighted edge {edge} is not drawn")
        letters = {letter for letter, _ in d.options}
        settled = not any(d is o for o in OPEN_ITEMS)
        if settled and (d.options or d.candidates):
            problems.append(f"{title}: a settled decision lists options")
        if not settled and len(d.options) < 2:
            problems.append(f"{title}: an open item needs at least two options")
        for c in d.candidates:
            if c.option not in letters:
                problems.append(f"{title}: candidate names unknown option {c.option!r}")
            for node in (c.source, c.target):
                if node not in d.nodes:
                    problems.append(f"{title}: candidate node {node!r} is not drawn")


# The commands the mask of the ``paused`` flag still admits; every other
# command, every tick row and every Result row but ``record_late_effect`` is
# refused while paused.
PAUSED_COMMANDS = frozenset(f"/upstreaming {name}" for name in (
    "resume", "park", "refresh", "retract-pr", "abandon", "track"))


def masked_while_paused(verb: str, t: Transition, source: str, target: str) -> bool:
    """Whether the mask of the ``paused`` flag refuses the row: then the
    row is taken only from a record that is not paused. While paused,
    convergence still runs but nothing new starts: a command other than the
    stops, a tick row, and a Result row other than ``record_late_effect``
    are refused, and so is an observation that moves the record to another
    state (but one that ends the contribution), bumps the revision, or
    charges a budget (a launch); an observation that keeps the state and the
    revision is folded and saved. The resume takes the next step
    from what was saved."""
    if any(verb in flag.set_by or verb in flag.cleared_by for flag in FLAGS.values()):
        return False
    if t.trigger == Trigger.COMMAND:
        return t.command not in PAUSED_COMMANDS
    if t.trigger == Trigger.TICK:
        return True
    if t.trigger == Trigger.RESULT:
        return verb != "record_late_effect"
    if t.trigger == Trigger.OBSERVATION:
        moves = target != source and LIFECYCLE[target].kind != "terminal"
        return moves or t.effects.revision == "bump" or bool(t.charges)
    return False


def requirement_edges():
    """Every row of the table, the rules expanded, and the setters and
    clearers of the flags from every state they apply in: (source, verb,
    transition, target)."""
    for e in table_edges():
        yield e.source, e.verb, e.transition, e.target
    for flag in FLAGS.values():
        for state, entry in LIFECYCLE.items():
            if entry.kind == "terminal":
                continue
            for verb, t in flag.set_by.items():
                yield state, verb, t, flag.set_moves.get(state, state)
            for verb, t in (*flag.cleared_by.items(), *flag.variants.items()):
                yield state, verb, t, state


def requirement_reason(source: str, verb: str, t: Transition, target: str,
                       name: str) -> str | None:
    """Why the row keeps or makes the requirement ``name`` of its target
    true, or ``None`` when nothing does: the source requires it and the
    effects keep it, a guard implies it, the effects establish it, or (for
    ``not_paused``) the mask of the flag refuses the row while paused."""
    invariant = INVARIANTS[name]
    if name in LIFECYCLE[source].requires and not invariant.destroy(t, verb):
        return "kept"
    if any(name in IMPLIES.get(guard, ()) for guard in t.guard) \
            and not invariant.destroy(t, verb):
        return "implied"
    if invariant.establish(t, verb):
        return "established"
    if name == "not_paused" and masked_while_paused(verb, t, source, target) \
            and not invariant.destroy(t, verb):
        return "masked"
    return None


def _check_state_requirements(problems: list[str]) -> None:
    """No row enters a state without the invariants the state requires
    (``State.requires``): every requirement of the target is kept from the
    source, implied by a guard of the row (``IMPLIES``), established by its
    effects, or (``not_paused``) assured by the mask of the flag. Fact
    guards never count. Every requirement names an invariant, and the verb
    that heals one names a row."""
    verbs = {e.verb for e in table_edges()}
    for key, state in LIFECYCLE.items():
        for name in state.requires:
            if name not in INVARIANTS:
                problems.append(f"{key}: requires {name!r}, which is not an invariant")
    for name, invariant in INVARIANTS.items():
        for verb in invariant.heal:
            if verb not in verbs:
                problems.append(f"invariant {name}: heals by {verb}, not a verb of the table")
    for guard, names in IMPLIES.items():
        for name in names:
            if name not in INVARIANTS:
                problems.append(f"IMPLIES[{guard!r}]: {name!r} is not an invariant")
    for source, verb, t, target in requirement_edges():
        for name in LIFECYCLE[target].requires:
            if name in INVARIANTS and requirement_reason(source, verb, t, target, name) is None:
                problems.append(f"{source} --{verb}--> {target}: nothing keeps, implies, or "
                                f"establishes {name!r}, which {target} requires")


def _check_always_rows(problems: list[str]) -> None:
    """A row whose guard is ``always`` always applies, so none of the
    refusals can occur: the mask of the flag does not refuse it, the
    requirements of its source cover those of its target and its effects
    keep them, and it sets no value the caller supplies."""
    for source, verb, t, target in requirement_edges():
        if t.guard != (ALWAYS,):
            continue
        where = f"{source} --{verb}--> {target}"
        if masked_while_paused(verb, t, source, target):
            problems.append(f"{where}: an `always` row is refused while paused")
        for name in LIFECYCLE[target].requires:
            if name not in LIFECYCLE[source].requires or INVARIANTS[name].destroy(t, verb):
                problems.append(f"{where}: an `always` row does not keep {name!r}")
        for entry in t.effects.sets:
            if "=" not in entry and entry not in (RERUNS, TASK_FEEDBACK):
                problems.append(f"{where}: an `always` row sets {entry}, a value the caller "
                                "supplies")
        if t.effects.task in ("allocate", "reallocate"):
            problems.append(f"{where}: an `always` row allocates a task the caller supplies")


# The transition engine's private names: a row is taken only by
# ``engine.try_apply_transition`` (and ``try_apply_one_of``,
# ``try_apply_command``), whose pure ``preconditions`` only the engine, the
# tests and this check use.
PRIVATE_ENGINE_NAMES = ("_apply_transition", "preconditions", "_evaluate", "_guards",
                        "apply_transition", "refusal", "resolve_command", "apply_command")


def engine_bindings(tree) -> tuple[set[str], dict[str, str]]:
    """The names a module (a parsed ``ast`` tree) binds to the engine: the
    ones that name the module (`import engine`, `import engine as e`, `x =
    e`) and the ones that name something in it (`from engine import a as b`
    gives ``{"b": "a"}``, `from engine import *` gives ``{"*": "*"}``)."""
    import ast

    modules: set[str] = set()
    names: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(a.asname or a.name for a in node.names if a.name == "engine")
        elif isinstance(node, ast.ImportFrom) and node.module == "engine" and not node.level:
            names.update({a.asname or a.name: a.name for a in node.names})
    grown = True
    while grown:
        grown = False
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Name) \
                    and node.value.id in modules:
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id not in modules:
                        modules.add(target.id)
                        grown = True
    return modules, names


def private_engine_names_in(tree) -> list[tuple[int, str]]:
    """Where a parsed module names a private name of the engine
    (``PRIVATE_ENGINE_NAMES``), however it reaches it: an attribute of the
    module under any alias, a name imported from it, a star import, or
    ``getattr`` of the module (a name that is not a constant string cannot
    be resolved, so it counts)."""
    import ast

    modules, names = engine_bindings(tree)
    registry = _sys_modules_bindings(tree)
    found: list[tuple[int, str]] = []
    for local, original in names.items():
        if original == "*" or original in PRIVATE_ENGINE_NAMES:
            found.append((0, f"from engine import {original}"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) \
                and node.value.id in modules and node.attr in PRIVATE_ENGINE_NAMES:
            found.append((node.lineno, f"engine.{node.attr}"))
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) \
                and node.func.id == "getattr" and node.args \
                and isinstance(node.args[0], ast.Name) and node.args[0].id in modules:
            attr = node.args[1] if len(node.args) > 1 else None
            if not (isinstance(attr, ast.Constant) and isinstance(attr.value, str)):
                found.append((node.lineno, "getattr of the engine by a computed name"))
            elif attr.value in PRIVATE_ENGINE_NAMES:
                found.append((node.lineno, f"getattr(engine, {attr.value!r})"))
        elif isinstance(node, ast.Name) and node.id in names \
                and names[node.id] in PRIVATE_ENGINE_NAMES \
                and isinstance(node.ctx, ast.Load):
            found.append((node.lineno, f"engine.{names[node.id]}"))
        # The namespace of the module, or the module reached by its name:
        # either one gives every name without the checks above.
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) \
                and node.value.id in modules and node.attr == "__dict__":
            found.append((node.lineno, "engine.__dict__"))
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) \
                and node.func.id in ("vars", "dir") and node.args \
                and isinstance(node.args[0], ast.Name) and node.args[0].id in modules:
            found.append((node.lineno, f"{node.func.id}(engine)"))
        elif isinstance(node, ast.Call) and _is_engine_lookup(node, registry):
            found.append((node.lineno, "the engine looked up by its name"))
        elif isinstance(node, ast.Subscript) and _mentions_engine(node.slice) \
                and _is_sys_modules(node.value, registry):
            found.append((node.lineno, "sys.modules['engine']"))
    return found


def _sys_modules_bindings(tree) -> tuple[set[str], set[str]]:
    """The names a parsed module binds to the ``sys`` module (`import sys`,
    `import sys as s`) and to ``sys.modules`` (`from sys import modules as
    m`, `m = sys.modules`), so a lookup of the engine through the module
    registry is found under any alias and a ``modules`` of anything else is
    not."""
    import ast

    sys_names: set[str] = set()
    registries: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            sys_names.update(a.asname or a.name for a in node.names if a.name == "sys")
        elif isinstance(node, ast.ImportFrom) and node.module == "sys" and not node.level:
            registries.update(a.asname or a.name for a in node.names if a.name == "modules")
    grown = True
    while grown:
        grown = False
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                value = node.value
                if isinstance(value, ast.Name) and value.id in sys_names:
                    bound, target = sys_names, node.targets
                elif _is_sys_modules(value, (sys_names, registries)):
                    bound, target = registries, node.targets
                else:
                    continue
                for t in target:
                    if isinstance(t, ast.Name) and t.id not in bound:
                        bound.add(t.id)
                        grown = True
    return sys_names, registries


def _is_sys_modules(node, registry: tuple[set[str], set[str]]) -> bool:
    """Whether ``node`` is ``sys.modules`` (the module bound under any
    name) or a name bound to it."""
    import ast

    sys_names, registries = registry
    if isinstance(node, ast.Name):
        return node.id in registries
    return isinstance(node, ast.Attribute) and node.attr == "modules" \
        and isinstance(node.value, ast.Name) and node.value.id in sys_names


def _mentions_engine(node) -> bool:
    import ast

    return isinstance(node, ast.Constant) and node.value == "engine"


def _is_engine_lookup(call, registry: tuple[set[str], set[str]]) -> bool:
    """``importlib.import_module("engine")``, ``__import__("engine")``, or
    ``sys.modules.get("engine")`` (``sys.modules`` under any name,
    ``_sys_modules_bindings``)."""
    import ast

    target = ast.unparse(call.func)
    return bool(call.args) and _mentions_engine(call.args[0]) and (
        target.endswith("import_module") or target == "__import__"
        or (isinstance(call.func, ast.Attribute) and call.func.attr == "get"
            and _is_sys_modules(call.func.value, registry)))


def private_engine_uses(root) -> list[str]:
    """Where a module of the repository, other than ``engine.py``, names a
    private name of the engine (``PRIVATE_ENGINE_NAMES``), under any alias
    (``private_engine_names_in``)."""
    import ast
    from pathlib import Path

    found = []
    for path in sorted((*Path(root).glob("pipeline/**/*.py"), *Path(root).glob("scripts/*.py"))):
        if path.name == "engine.py":
            continue
        for lineno, what in private_engine_names_in(ast.parse(path.read_text())):
            found.append(f"{path.name}:{lineno}: {what}")
    return found


def check_table(policy: dict | None = None) -> list[str]:
    """Every consistency problem of the lifecycle tables; empty when coherent."""

    if policy is None:
        from pipeline import common
        policy = common.load_policy()
    problems: list[str] = []
    if not _check_graph("", LIFECYCLE, INITIAL_STATE,
                        lambda k: LIFECYCLE[k].kind == "terminal", problems):
        return problems
    _check_states(problems)
    _check_rules(problems)
    _check_feedback(problems)
    _check_reruns(problems)
    _check_failed_task_restarts(problems)
    _check_settled_rows(problems)
    _check_patch_task(problems)
    _check_exclusive_observations(problems)
    _check_submission(problems)
    _check_reminder_policy(policy, problems)
    _check_no_automatic_planning(problems)
    _check_flags(problems)
    _check_budgets(policy, problems)
    _check_due_task(problems)
    _check_task_identity(problems)
    _check_human_waits(problems)
    _check_counter_restarts(problems)
    _check_state_requirements(problems)
    _check_always_rows(problems)
    for use in private_engine_uses(REPOSITORY_ROOT):
        problems.append(f"{use}: a row is taken only through engine.try_apply_transition")

    # Constants used elsewhere in this module.
    writes = {state_phase(k) for k, s in LIFECYCLE.items() if s.writes}
    if writes != set(WRITE_PHASES):
        problems.append(f"fork-writing phases {sorted(writes)} differ from WRITE_PHASES")
    phases = {state_phase(k) for k in LIFECYCLE}
    if INITIAL_VERB in {e.verb for e in table_edges()}:
        problems.append(f"initial verb {INITIAL_VERB!r} is also a table transition")
    for phase in (*DIAGRAM_PHASE_IDS, *NO_AUTOMATIC_PARK):
        if phase not in phases:
            problems.append(f"unknown phase {phase!r} in a table constant")
    _check_diagrams(problems)
    return problems


def table_summary() -> str:
    ends = sum(1 for s in LIFECYCLE.values() if s.kind == "terminal")
    transitions = sum(len(s.transitions) for s in LIFECYCLE.values())
    rule_rows = sum(1 for e in table_edges() if is_rule_row(e))
    verbs = len({e.verb for e in table_edges()})
    return (f"{len(LIFECYCLE)} states ({ends} end states), {transitions} transitions "
            f"({rule_rows} expanded from {len(RULES)} rules) with {verbs} verbs, "
            f"{len(FLAGS)} flag{'' if len(FLAGS) == 1 else 's'}, {len(BUDGETS)} budgets")
