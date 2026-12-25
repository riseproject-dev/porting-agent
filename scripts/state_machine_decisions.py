# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Decisions about the lifecycle table in ``lifecycle.py``.

``RULES_BEHIND`` are the rules the decisions follow. ``DECISIONS`` are
settled: each records its topic, the decision, and the slice of the table that
now holds it. ``FURTHER_CHANGES`` are settled changes that are not one of the
numbered decisions. ``SETTLED_OPEN_ITEMS`` are the items that were open after
those and are settled now, in the order of their numbers. ``OPEN_ITEMS`` are
not settled: each states what the table does today and the options; they are
numbered after the settled ones.

Every item names the table states and verbs it concerns. ``edges`` are table
rows (``(from_node, verb)``) drawn solid, ``highlighted`` are the rows the item
is about (drawn thick), and ``candidates`` are edges an option of an open item
would add (drawn dashed). A node written ``state+flag`` is ``state`` with that
flag set. The page is
rendered by ``scripts/generate_state_machine_doc.py``.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Candidate:
    source: str
    label: str
    target: str
    option: str


@dataclass(frozen=True)
class Item:
    title: str
    question: str
    text: str
    nodes: tuple[str, ...] = ()
    edges: tuple[tuple[str, str], ...] = ()
    highlighted: tuple[tuple[str, str], ...] = ()
    options: tuple[tuple[str, str], ...] = ()
    candidates: tuple[Candidate, ...] = ()


# The rules the settled decisions follow.
RULES_BEHIND: tuple[str, ...] = (
    "Infrastructure exhaustion goes to the phase's `waiting_human`. It never ends the generation.",
    "Park means \"the approach is not working\" or \"a human said stop\". Nothing parks from "
    "`upstream_review` automatically.",
    "A Result is reused only while the pipeline ran continuously. Any stop of unknown length "
    "(pause, human wait, park) invalidates it; the next step is a fresh task.",
    "The pipeline never plans again on its own. Planning runs again only by "
    "`/upstreaming refresh`: after a park it starts a new generation, and elsewhere it keeps "
    "the fork and the development PR. An exhausted budget waits for a human.",
    "Every row with a `Task: allocate` or `Task: reallocate` effect charges one per-generation "
    "counter, `task_total`. `lifecycle check` verifies this.",
    "Prefer a guard or a derived status over a new state or flag.",
    "Every stop clears the requested task: the flag set verbs, `park_contribution`, "
    "`abandon`, and every other transition that ends the generation. A Result that arrives "
    "after the stop is not folded, and a branch its worker run already pushed is recorded by "
    "head observation.",
)

DECISIONS: tuple[Item, ...] = (
    Item(
        "Pause semantics",
        "What `pause` stops, and whether `resume_pause` changes the revision.",
        "`pause` clears the requested task and records `paused_at`. A Result that arrives "
        "after the pause is not folded, and a head its worker run pushed is recorded by head "
        "observation. `resume_pause` bumps the "
        "revision, so a Result that lands during the pause no longer matches and takes "
        "`record_late_effect`. While paused, observations still converge, but "
        "no new outward work starts and no observation moves the record to its next state: an "
        "observation that keeps the state and the revision (an explanation, a review comment "
        "fence) is folded and saved, and an observation that would move the record to another "
        "state (but one that ends it), bump the revision, or charge a budget is read again "
        "after the resume. The controller makes no remote effect for a paused contribution, "
        "and the first pass after the resume reads what exists before it writes (see \"A "
        "pause holds back what would move the record\"). "
        "The final check before a fork write reads `paused`.",
        ("development.agent_running", "development.fix_needed+paused", "development.fix_needed",
         "development.waiting_ci", "development.waiting_ci+paused"),
        edges=(("development.agent_running", "pause"),
               ("development.fix_needed+paused", "resume_pause"),
               ("development.waiting_ci", "pause"),
               ("development.waiting_ci+paused", "resume_pause")),
        highlighted=(("development.agent_running", "pause"),
                     ("development.fix_needed+paused", "resume_pause"),
                     ("development.waiting_ci+paused", "resume_pause")),
    ),
    Item(
        "The generation fence after a park",
        "Whether `restart_generation` waits for work of the ended generation, and how a late "
        "Result of that generation is kept out of the new one.",
        "The generation is part of the task identity. A Result of another generation is never "
        "folded and the final check before a fork write refuses it; it takes "
        "`record_late_effect`. The task is cleared at park and at abandon, so a worker run "
        "that was running when the generation ended never keeps `restart_generation` from "
        "applying; a branch it already pushed is recorded by head observation in the phases "
        "that observe the head. `restart_generation` has no guard on work in flight: the "
        "controller makes every remote effect within one pass and stores nothing open between "
        "runs, so a parked contribution has nothing left to wait for. Its guards are the "
        "exact revision and \"no open upstream PR\".",
        ("development.agent_running", "parked.idle", "queued.idle"),
        edges=(("development.agent_running", "park_contribution"),
               ("parked.idle", "record_late_effect"),
               ("parked.idle", "restart_generation")),
        highlighted=(("parked.idle", "restart_generation"), ("parked.idle", "record_late_effect")),
    ),
    Item(
        "Resume targets of recorded human waits in upstream review",
        "Where a resume from `upstream_review.waiting_human` leads.",
        "Two verbs, each guarded by the pending action, so exactly one applies. "
        "`resume_upstream_review` leads to `upstream_review.waiting_ci_or_review` after a closed PR that "
        "is observed open again, after a reviewer was answered, and after a head change. "
        "`resume_upstream_revision` leads to `upstream_review.fix_needed` only when a revision "
        "task failed. Dispatch exhaustion does not park.",
        ("upstream_review.agent_running", "upstream_review.waiting_human",
         "upstream_review.waiting_ci_or_review", "upstream_review.fix_needed"),
        edges=(("upstream_review.agent_running", "exhaust_failed_tasks"),
               ("upstream_review.waiting_ci_or_review", "record_pr_closed_unmerged"),
               ("upstream_review.waiting_human", "resume_upstream_review"),
               ("upstream_review.waiting_human", "resume_upstream_revision")),
        highlighted=(("upstream_review.waiting_human", "resume_upstream_review"),
                     ("upstream_review.waiting_human", "resume_upstream_revision")),
    ),
    Item(
        "Handoff entry and the handoff commands",
        "Whether `handoff.awaiting_submission`, `submit_upstream`, and the observed "
        "`verify_upstream_pr` replace the `request-handoff`, `approve-handoff`, and "
        "`register-upstream-pr` commands.",
        "They do. Nomination enters `handoff.awaiting_submission`, one `submit_upstream` command "
        "drives the handoff, and `verify_upstream_pr` is an observation. The three commands are "
        "retired. The reminder in `handoff.waiting_upstream_pr` states when an observed PR does "
        "not match.",
        ("development.waiting_ci", "handoff.awaiting_submission", "handoff.preparing",
         "handoff.waiting_upstream_pr", "upstream_review.waiting_ci_or_review"),
        edges=(("development.waiting_ci", "nominate_for_handoff"),
               ("handoff.awaiting_submission", "submit_upstream"),
               ("handoff.waiting_upstream_pr", "record_reminder"),
               ("handoff.waiting_upstream_pr", "verify_upstream_pr")),
        highlighted=(("handoff.awaiting_submission", "submit_upstream"),
                     ("handoff.waiting_upstream_pr", "verify_upstream_pr")),
    ),
    Item(
        "One terminal phase for work that is not needed",
        "Whether `closed.idle` with `terminal_reason` replaces the separate terminal phases "
        "`no_work`, `deferred`, `abandoned`, and `already_released`.",
        "It does: one `closed.idle` with `terminal_reason`. Existing records are migrated.",
        ("queued.idle", "planning.agent_running", "parked.idle", "closed.idle"),
        edges=(("queued.idle", "withdraw_request"),
               ("planning.agent_running", "close_planning"),
               ("parked.idle", "abandon")),
        highlighted=(("queued.idle", "withdraw_request"),
                     ("planning.agent_running", "close_planning"),
                     ("parked.idle", "abandon")),
    ),
    Item(
        "Capacity waits",
        "Whether lack of capacity is an activity.",
        "It is not. There is no `waiting_capacity` state or flag: the contribution stays in "
        "its state while a guard such as a bound upstream identity does not hold, and the "
        "status page shows the unmet guard. No cap applies to the tasks in flight. No runner queue is a guard: the planner and the worker "
        "run on GitHub-hosted runners.",
        ("planning.idle", "planning.agent_running", "development.agent_running"),
        edges=(("planning.idle", "dispatch_planning"),
               ("development.agent_running", "open_development_pr"),),
        highlighted=(("planning.idle", "dispatch_planning"),),
    ),
    Item(
        "Repair-budget exhaustion",
        "Where repair-budget exhaustion is decided, and what it does.",
        "Exhaustion is decided at `development.fix_needed` only. When "
        "`failed_tasks` is exhausted while `task_total` remains, "
        "the tick row `exhaust_failed_tasks` leads to `development.waiting_human` with the "
        "pending action `repair_budget_exhausted` and the exhausted counter in "
        "`pending_human_action.counter`. No planning runs again on its own and nothing parks: "
        "a human comments on the tracking issue and posts `/upstreaming resume`, which starts "
        "that counter again and requests a task that carries the comment as steering, or "
        "posts `/upstreaming refresh`, which runs complete planning again.",
        ("development.agent_running", "development.fix_needed", "development.waiting_human",
         "queued.idle"),
        edges=(("development.agent_running", "reject_patch_proposal"),
               ("development.fix_needed", "request_repair"),
               ("development.fix_needed", "exhaust_failed_tasks"),
               ("development.waiting_human", "resume_development"),
               ("development.waiting_human", "refresh_planning")),
        highlighted=(("development.fix_needed", "exhaust_failed_tasks"),
                     ("development.waiting_human", "resume_development")),
    ),
    Item(
        "Planning retry budget",
        "Which budget `reject_plan` charges.",
        "`failed_tasks`, the count of agent tasks in a row that did not succeed, with the "
        "key `retries.failed_tasks` (3). A Result without a plan charges it too instead of "
        "going straight to `planning.waiting_human`.",
        ("planning.idle", "planning.agent_running", "planning.waiting_human"),
        edges=(("planning.idle", "dispatch_planning"),
               ("planning.agent_running", "reject_plan"),
               ("planning.agent_running", "exhaust_failed_tasks"),
               ("planning.waiting_human", "resume_planning")),
        highlighted=(("planning.agent_running", "reject_plan"),
                     ("planning.agent_running", "exhaust_failed_tasks")),
    ),
    Item(
        "A push that does not land, and its resume",
        "What a worker run whose push did not land takes, and where `resume_development` "
        "leads after its recovery is exhausted.",
        "A worker run whose push did not land on the branch is a task graph terminal without a "
        "usable Result: `allocate_task_retry` requests the task again within `failed_tasks` "
        "and `task_total`, and once those are spent `exhaust_failed_tasks` waits for a human with "
        "`task_failed`. `resume_development` leads to `development.fix_needed` and requests a "
        "fresh task. A push that landed is accepted only from the branch head the controller "
        "reads.",
        ("development.agent_running", "development.fix_needed", "development.waiting_human"),
        edges=(("development.agent_running", "allocate_task_retry"),
               ("development.agent_running", "exhaust_failed_tasks"),
               ("development.waiting_human", "resume_development")),
        highlighted=(("development.agent_running", "exhaust_failed_tasks"),
                     ("development.waiting_human", "resume_development")),
    ),
    Item(
        "Launch and task recovery exhaustion targets",
        "Whether a run that never started and a run without a Result lead to the same place.",
        "Both wait for a human: a task whose run never started is recovered like one whose "
        "run ended without a usable Result, within `failed_tasks`, and its exhaustion leads "
        "to the phase's `waiting_human` in planning, development, and upstream review (one "
        "row, `exhaust_failed_tasks`). An "
        "observed development PR that does not match the record takes `record_pr_mismatch` to "
        "`development.waiting_human`.",
        ("development.agent_running", "development.waiting_ci", "development.waiting_human"),
        edges=(("development.agent_running", "exhaust_failed_tasks"),
               ("development.waiting_ci", "record_pr_mismatch")),
        highlighted=(("development.agent_running", "exhaust_failed_tasks"),
                     ("development.waiting_ci", "record_pr_mismatch")),
    ),
    Item(
        "Where park and refresh apply",
        "From which states `park_contribution` and `refresh_planning` are accepted.",
        "`park_contribution` is one rule: every non-terminal state, "
        "except `handoff.waiting_upstream_pr`, `release_wait.*`, and `upstream_review.*` other "
        "than `upstream_review.waiting_human`. `refresh_planning` stays explicit: "
        "`development.fix_needed`, `development.waiting_ci`, "
        "`development.waiting_human`, `handoff.awaiting_submission`, and "
        "`handoff.waiting_upstream_pr`. Both are accepted while paused.",
        ("development.agent_running", "development.waiting_ci", "handoff.awaiting_submission",
         "handoff.waiting_upstream_pr", "queued.idle", "parked.idle"),
        edges=(("development.agent_running", "park_contribution"),
               ("development.waiting_ci", "park_contribution"),
               ("development.waiting_ci", "refresh_planning"),
               ("handoff.awaiting_submission", "park_contribution"),
               ("handoff.awaiting_submission", "refresh_planning"),
               ("handoff.waiting_upstream_pr", "refresh_planning")),
        highlighted=(("development.agent_running", "park_contribution"),
                     ("development.waiting_ci", "refresh_planning"),
                     ("handoff.waiting_upstream_pr", "refresh_planning")),
    ),
    Item(
        "Return path after refresh",
        "Where a refreshed planning that decides to develop leads.",
        "`admit_development` leads to `development.fix_needed` on the fork, the head and the "
        "development PR the record names: `provision_fork` reused them before the planning "
        "ran. One row admits a first and a refreshed plan.",
        ("development.fix_needed", "queued.idle", "planning.agent_running"),
        edges=(("development.fix_needed", "refresh_planning"),
               ("planning.agent_running", "admit_development"),),
        highlighted=(("planning.agent_running", "admit_development"),),
    ),
    Item(
        "Park by plan decision and park by command",
        "Whether parking from planning is one verb or two.",
        "Two verbs. `park_planning` is the Result transition taken on a plan decision and "
        "no longer carries the `/upstreaming park` label; `park_contribution` is the command.",
        ("planning.idle", "planning.agent_running", "parked.idle"),
        edges=(("planning.agent_running", "park_planning"),
               ("planning.agent_running", "park_contribution"),
               ("planning.idle", "park_contribution")),
        highlighted=(("planning.agent_running", "park_planning"),),
    ),
    Item(
        "Beginning the planning",
        "Whether `begin_provisioning`, `provision_fork` and `dispatch_planning` are separate "
        "writes.",
        "Three transitions, written in three commits.",
        ("queued.idle", "queued.provisioning", "planning.idle", "planning.agent_running"),
        edges=(("queued.idle", "begin_provisioning"),
               ("queued.provisioning", "provision_fork"),
               ("planning.idle", "dispatch_planning"),),
        highlighted=(("queued.idle", "begin_provisioning"),
               ("queued.provisioning", "provision_fork"),
               ("planning.idle", "dispatch_planning"),),
    ),
    Item(
        "Provisioning failures",
        "How provisioning failures are recovered, and whether the `approve-scope` and "
        "`provision` commands stay.",
        "`approve-scope` and `provision` are retired. The `provisioning_attempts` budget and "
        "`exhaust_provisioning_attempts` are removed; a human parks explicitly. The "
        "controller provisions the fork itself in `queued.provisioning`, before planning. A "
        "temporary failure is tried again by the next pass within `github_failures`; "
        "exhausting it waits for a human and does not park. A definite failure waits for a "
        "human at once. The wait is `queued.waiting_human`: there is no provisioning phase.",
        ("queued.idle",
         "queued.provisioning",
         "queued.waiting_human",
         "planning.idle",
         "parked.idle"),
        edges=(("queued.provisioning", "provision_fork"),
               ("queued.provisioning", "record_provisioning_failure"),
               ("queued.provisioning", "require_provisioning_intervention"),
               ("queued.waiting_human", "resume_provisioning"),
               ("queued.waiting_human", "park_contribution"),),
        highlighted=(("queued.waiting_human", "resume_provisioning"),
               ("queued.waiting_human", "park_contribution"),),
    ),
    Item(
        "Upstream revision outcomes",
        "What happens when a revision task in upstream review is rejected or reports no change.",
        "A rejected proposal takes `reject_patch_proposal` to `upstream_review.fix_needed` and "
        "charges `failed_tasks`. When no change is needed, `require_reviewer_answer` leads to "
        "`upstream_review.waiting_human` with a pending action to answer the reviewer. "
        "A pushed revision that fails a check made after the push takes "
        "`reject_pushed_revision` to `upstream_review.fix_needed` and charges `failed_tasks`. "
        "`upstream_review.agent_running` has `allocate_task_retry` and "
        "`exhaust_failed_tasks`. Every exhaustion in upstream review leads to "
        "`upstream_review.waiting_human`.",
        ("upstream_review.waiting_ci_or_review", "upstream_review.fix_needed", "upstream_review.agent_running",
         "upstream_review.waiting_human"),
        edges=(("upstream_review.fix_needed", "request_upstream_revision"),
               ("upstream_review.agent_running", "record_pushed_revision"),
               ("upstream_review.agent_running", "reject_patch_proposal"),
               ("upstream_review.agent_running", "reject_pushed_revision"),
               ("upstream_review.agent_running", "require_reviewer_answer"),
               ("upstream_review.agent_running", "allocate_task_retry"),
               ("upstream_review.agent_running", "exhaust_failed_tasks"),
               ("upstream_review.fix_needed", "exhaust_failed_tasks")),
        highlighted=(("upstream_review.agent_running", "reject_patch_proposal"),
                     ("upstream_review.agent_running", "reject_pushed_revision"),
                     ("upstream_review.agent_running", "require_reviewer_answer"),
                     ("upstream_review.agent_running", "exhaust_failed_tasks")),
    ),
    Item(
        "Commands without table rows",
        "Which commands become table rows and which are retired.",
        "Retired: `request-handoff`, `approve-handoff`, `register-upstream-pr`, "
        "`approve-scope`, `provision`, `restart`, `clarify`, `revise-scope`, and "
        "`force-develop`. `abandon` leads to `closed.idle` with "
        "`terminal_reason=abandoned`, from `parked.idle` and from every state that can be parked. `/upstreaming refresh` from `parked.idle` accepts an "
        "optional class, paths, and reason, stored as `admission_override`; "
        "`restart_generation` still runs the complete planning, and `admit_development` "
        "accepts a verified plan decision develop, or a decision park with a recorded "
        "override. `authorize-followup` is an intake command outside the table.",
        ("parked.idle",
         "closed.idle",
         "queued.idle",
         "planning.agent_running",
         "development.fix_needed"),
        edges=(("parked.idle", "abandon"),
               ("parked.idle", "restart_generation"),
               ("planning.agent_running", "admit_development"),),
        highlighted=(("parked.idle", "abandon"),
               ("parked.idle", "restart_generation"),),
    ),
    Item(
        "Observations and outcomes without verbs",
        "Whether CI passing without nomination, a CI access wait, and a withdrawn obsolete repair "
        "become table verbs.",
        "None does; all three leave the controller. Green CI without nomination stays in "
        "`development.waiting_ci`. A CI access failure is collector health, not contribution "
        "state. An obsolete repair is not withdrawn; its Result is judged stale on arrival and "
        "takes `record_late_effect`.",
        ("development.agent_running", "development.waiting_ci", "handoff.awaiting_submission"),
        edges=(("development.agent_running", "record_pushed_patch"),
               ("development.agent_running", "record_late_effect"),
               ("development.waiting_ci", "nominate_for_handoff")),
        highlighted=(("development.agent_running", "record_late_effect"),),
    ),
    Item(
        "Late Results during handoff",
        "What a late Result does in the handoff states.",
        "One rule for every state: a Result that does not match the current generation, "
        "revision, and a requested task is recorded by `record_late_effect` and never changes "
        "state. `record_head_change` leads from `handoff.awaiting_submission` to "
        "`development.waiting_ci`, bumps the revision, and clears the CI evidence. "
        "`return_for_repair` from `handoff.preparing` also fires when the upstream branch does not "
        "resolve to the clean head, and then keeps the recorded CI evidence.",
        ("handoff.awaiting_submission", "handoff.preparing", "development.waiting_ci",
         "development.fix_needed"),
        edges=(("handoff.awaiting_submission", "record_late_effect"),
               ("handoff.awaiting_submission", "record_head_change"),
               ("handoff.preparing", "return_for_repair")),
        highlighted=(("handoff.awaiting_submission", "record_late_effect"),
                     ("handoff.awaiting_submission", "record_head_change"),
                     ("handoff.preparing", "return_for_repair")),
    ),
    Item(
        "Budget keys",
        "Whether budgets get their own `policy.yaml` keys.",
        "Keys are split by what is spent. `task_total` reads "
        "`retries.max_tasks_per_contribution`, `failed_tasks` reads `retries.failed_tasks`, "
        "`test_reruns` reads `retries.test_reruns`, and `github_failures` reads "
        "`retries.github_failures`. The reminder interval reads "
        "`human_sla_business_days.reminder`. Each Result records its token usage in the events.",
        ("planning.idle", "planning.agent_running", "planning.waiting_human"),
        edges=(("planning.agent_running", "allocate_task_retry"),
               ("planning.agent_running", "reject_plan"),
               ("planning.agent_running", "exhaust_failed_tasks"),
               ("planning.waiting_human", "record_reminder")),
        highlighted=(("planning.agent_running", "allocate_task_retry"),
                     ("planning.agent_running", "reject_plan"),
                     ("planning.waiting_human", "record_reminder")),
    ),
    Item(
        "Flaky CI reruns",
        "How a CI failure is classified before a rerun.",
        "The repair worker classifies. A Result reporting a failure not caused by the patch takes "
        "`request_ci_rerun` from `development.agent_running` to `development.waiting_ci` and "
        "charges `test_reruns`; it replaces `record_no_change`. When `test_reruns` is "
        "exhausted, or the task carries feedback, the outcome counts as "
        "`reject_patch_proposal`. The collector reruns on its "
        "own only jobs that were cancelled or lost their runner, in `development.waiting_ci` and "
        "`handoff.preparing`, within the same `test_reruns` of the head. Upstream CI is never "
        "rerun.",
        ("development.agent_running", "development.waiting_ci", "development.fix_needed",
         "handoff.preparing"),
        edges=(("development.agent_running", "request_ci_rerun"),
               ("development.agent_running", "reject_patch_proposal"),
               ("development.waiting_ci", "record_ci_failure"),
               ("development.waiting_ci", "rerun_interrupted_ci"),
               ("handoff.preparing", "rerun_interrupted_ci")),
        highlighted=(("development.agent_running", "request_ci_rerun"),
                     ("development.waiting_ci", "rerun_interrupted_ci"),
                     ("handoff.preparing", "rerun_interrupted_ci")),
    ),
    Item(
        "Revision bumps",
        "Which rows bump the revision.",
        "One rule: revision +1 on every transition that invalidates requested or approved "
        "work, and on every resume, flags included. No other row bumps; `provision_fork` has "
        "no bump. `scripts/check-lifecycle.py` enforces the rule on every row.",
        ("queued.provisioning",
         "planning.idle",
         "handoff.preparing",
         "handoff.waiting_human",
         "release_wait.idle",
         "release_wait.waiting_human"),
        edges=(("queued.provisioning", "provision_fork"),
               ("handoff.preparing", "exhaust_github_failures"),
               ("handoff.waiting_human", "resume_handoff"),
               ("release_wait.idle", "require_release_intervention"),
               ("release_wait.waiting_human", "resume_release_observation"),),
        highlighted=(("queued.provisioning", "provision_fork"),
               ("handoff.waiting_human", "resume_handoff"),
               ("release_wait.waiting_human", "resume_release_observation"),),
    ),
    Item(
        "Blocked flag",
        "Whether a block changes the activity, and whether `blocked` is a flag of its own.",
        "A block does not change the activity. `blocked` is merged into `paused`: one flag with "
        "a reason and who set it, a human or the controller. The controller sets it when the "
        "upstream identity changes. The `block` command is retired; `pause` accepts an optional "
        "reason.",
        ("development.waiting_ci", "development.waiting_ci+paused"),
        edges=(("development.waiting_ci", "pause"),
               ("development.waiting_ci", "pause_on_identity_change"),
               ("development.waiting_ci+paused", "resume_pause")),
        highlighted=(("development.waiting_ci", "pause"),
                     ("development.waiting_ci", "pause_on_identity_change")),
    ),
    Item(
        "Remote effects",
        "Whether remote effects get their own table.",
        "They do not. The controller makes every remote effect itself, in a pass of its "
        "reconcile step before the tick: it reads, writes only what is absent, and reads "
        "back. A matching read-back takes a row of this table (`open_development_pr`, "
        "`confirm_clean_head`, `confirm_submission_package`); a failed call takes none and is "
        "counted in `github_failures`. Nothing about an effect is stored between runs, so they "
        "have no table of their own. The human waits of "
        "the handoff effects are one `handoff.waiting_human`.",
        ("development.agent_running", "handoff.preparing", "handoff.waiting_upstream_pr",
         "handoff.waiting_human"),
        edges=(("development.agent_running", "open_development_pr"),
               ("handoff.preparing", "confirm_clean_head"),
               ("handoff.preparing", "confirm_submission_package"),
               ("handoff.preparing", "exhaust_github_failures"),),
        highlighted=(("handoff.preparing", "confirm_clean_head"),
                     ("handoff.preparing", "confirm_submission_package"),),
    ),
)

FURTHER_CHANGES: tuple[Item, ...] = (
    Item(
        "Planning runs again only by command",
        "Whether the pipeline makes a new plan on its own after a stop or an exhausted budget.",
        "It does not. Planning runs again only by `/upstreaming refresh`: `refresh_planning` "
        "keeps the fork and the development PR, and `restart_generation` starts a new "
        "generation after a park. A resume, however long the stop lasted, takes the normal "
        "resume row of its state, and an exhausted repair budget waits for a human "
        "(`exhaust_failed_tasks`). `lifecycle check` verifies that every row that records "
        "a refresh or leads to `queued.idle` from a state after the queued phase is taken by "
        "that command. The planner of a "
        "refresh carries the history of everything before it.",
        ("development.waiting_ci+paused", "development.waiting_ci", "development.waiting_human",
         "development.fix_needed", "queued.idle"),
        edges=(("development.waiting_ci+paused", "resume_pause"),
               ("development.waiting_human", "resume_development"),
               ("development.waiting_human", "refresh_planning"),
               ("development.waiting_ci", "refresh_planning")),
        highlighted=(("development.waiting_human", "refresh_planning"),
                     ("development.waiting_ci", "refresh_planning")),
    ),
    Item(
        "Budgets",
        "What each budget counts and where its exhaustion leads.",
        "Every row that allocates or reallocates a task charges the per-generation `task_total`. "
        "`provisioning_attempts` and `repair_attempts_total` are removed. Exhaustion of an "
        "infrastructure budget leads to a human wait of the same phase and never ends the "
        "generation. The budgets table of the lifecycle table page lists every budget with its "
        "charge, counter, limit, and exhaustion.",
        ("planning.idle", "planning.agent_running", "planning.waiting_human"),
        edges=(("planning.idle", "dispatch_planning"),
               ("planning.idle", "exhaust_task_total"),
               ("planning.agent_running", "allocate_task_retry"),
               ("planning.agent_running", "exhaust_failed_tasks")),
        highlighted=(("planning.idle", "dispatch_planning"),
                     ("planning.idle", "exhaust_task_total"),
                     ("planning.agent_running", "exhaust_failed_tasks")),
    ),
    Item(
        "No automatic park from upstream review",
        "A generation restarted after an automatic park would write the fork ref that is the "
        "upstream PR head.",
        "`exhaust_failed_tasks` no longer parks from "
        "`upstream_review`; it waits for a human. `restart_generation` requires that no "
        "upstream PR is open.",
        ("upstream_review.agent_running", "upstream_review.fix_needed",
         "upstream_review.waiting_human", "parked.idle", "queued.idle"),
        edges=(("upstream_review.agent_running", "exhaust_failed_tasks"),
               ("upstream_review.fix_needed", "exhaust_failed_tasks"),
               ("upstream_review.waiting_human", "park_contribution"),
               ("parked.idle", "restart_generation")),
        highlighted=(("upstream_review.agent_running", "exhaust_failed_tasks"),
                     ("upstream_review.fix_needed", "exhaust_failed_tasks"),
                     ("parked.idle", "restart_generation")),
    ),
    Item(
        "Every task allocation is charged",
        "`request_patch` and `record_no_change` charged nothing, so the first patch could "
        "loop without bound, and with CI evidence on the head it had no automatic exit.",
        "`request_patch` charges `task_total`, `request_ci_rerun` replaces `record_no_change`, "
        "and `discard_stale_patch` leads to `development.fix_needed`.",
        ("development.agent_running", "development.waiting_ci", "development.fix_needed"),
        edges=(("development.fix_needed", "request_patch"),
               ("development.agent_running", "discard_stale_patch"),
               ("development.agent_running", "request_ci_rerun"),
               ("development.fix_needed", "request_repair")),
        highlighted=(("development.fix_needed", "request_patch"),
                     ("development.agent_running", "discard_stale_patch")),
    ),
    Item(
        "Reminders for every human step",
        "`handoff.awaiting_submission` had no reminder although it is the only mandatory human "
        "step.",
        "`record_reminder` is a rule of the `gate`, `human_wait`, and `locked` kinds.",
        ("handoff.awaiting_submission", "handoff.preparing"),
        edges=(("handoff.awaiting_submission", "record_reminder"),
               ("handoff.awaiting_submission", "submit_upstream")),
        highlighted=(("handoff.awaiting_submission", "record_reminder"),),
    ),
    Item(
        "Head change in upstream review",
        "`upstream_review.waiting_ci_or_review` had no head-change row.",
        "A head change that the pipeline did not push takes `record_head_change` to "
        "`upstream_review.waiting_human`. The head a revision task of the pipeline pushed is "
        "recorded by `record_pushed_revision` (or by `reject_pushed_revision` when a check made "
        "after the push failed), at a new revision, from the head the controller read on the "
        "upstream branch; a push that did not land leaves the task without a usable Result.",
        ("upstream_review.agent_running", "upstream_review.waiting_ci_or_review",
         "upstream_review.waiting_human"),
        edges=(("upstream_review.waiting_ci_or_review", "record_head_change"),
               ("upstream_review.agent_running", "record_pushed_revision")),
        highlighted=(("upstream_review.waiting_ci_or_review", "record_head_change"),),
    ),
    Item(
        "Explanations in upstream review",
        "Replies to reviewers are only safe on the development PR.",
        "In `upstream_review`, `record_explanation` records the comment and links it from the "
        "event log of the website; nothing is posted on the upstream PR.",
        ("upstream_review.waiting_ci_or_review",),
        edges=(("upstream_review.waiting_ci_or_review", "record_explanation"),),
        highlighted=(("upstream_review.waiting_ci_or_review", "record_explanation"),),
    ),
    Item(
        "Infrastructure failure of the branch write",
        "Which row a failed write of the upstream branch takes in "
        "`handoff.preparing`.",
        "None while calls remain: a failed or unclear call of the lease write is counted in "
        "`github_failures` beside the table, and the next pass reads the branch and writes only "
        "what is absent. Once the count is spent, `exhaust_github_failures` leads to "
        "the human wait `handoff.waiting_human`, like the other handoff effect, and "
        "`resume_handoff` starts the count again.",
        ("handoff.preparing", "handoff.waiting_human"),
        edges=(("handoff.preparing", "exhaust_github_failures"),
               ("handoff.waiting_human", "resume_handoff"),
               ("handoff.preparing", "confirm_clean_head"),),
        highlighted=(("handoff.preparing", "exhaust_github_failures"),
                     ("handoff.waiting_human", "resume_handoff"),),
    ),
    Item(
        "Resumes of handoff and release waits bump the revision",
        "Whether `resume_handoff` and `resume_release_observation` bump the revision, like the "
        "other resumes.",
        "They bump it, like every resume.",
        ("handoff.preparing", "handoff.waiting_human"),
        edges=(("handoff.preparing", "exhaust_github_failures"),
               ("handoff.waiting_human", "resume_handoff")),
        highlighted=(("handoff.waiting_human", "resume_handoff"),),
    ),
    Item(
        "Three exits from the locked upstream-PR wait",
        "`handoff.waiting_upstream_pr` was defined as having exactly two exits.",
        "It has three: `verify_upstream_pr`, `retract_submission`, and `refresh_planning`, "
        "the last with the guards of `retract_submission` (exact revision, exact clean head). "
        "The check enforces the three exits.",
        ("handoff.waiting_upstream_pr", "upstream_review.waiting_ci_or_review", "development.fix_needed",
         "queued.idle"),
        edges=(("handoff.waiting_upstream_pr", "verify_upstream_pr"),
               ("handoff.waiting_upstream_pr", "retract_submission"),
               ("handoff.waiting_upstream_pr", "refresh_planning")),
        highlighted=(("handoff.waiting_upstream_pr", "refresh_planning"),),
    ),
    Item(
        "An error in one contribution's processing",
        "Whether an unexpected error while the controller processes one contribution stops the "
        "tick for every contribution.",
        "It does not. Staging is all or nothing per contribution: everything the tick staged "
        "for the contribution (record, events, evidence) is discarded, none of its "
        "effects is requested, and the tick continues with the other contributions. The "
        "controller then takes `pause_on_processing_error` on the record as it was committed "
        "before the tick: a set verb of `paused` that applies in every non-terminal state and "
        "keeps the state. It records the error class, the message, and the run id in "
        "`paused_reason`, `paused_by=controller`, and `paused_at`, and follows the pause "
        "semantics: the requested task is cleared, and `resume_pause` bumps the revision. The error is posted on the tracking "
        "issue and listed in the tick report under `alerts`. Errors in two or more "
        "contributions in one tick are a pipeline failure: the whole tick stops, nothing is "
        "committed, and no contribution is paused. An error outside any contribution (state "
        "load, policy, schema validation of the store, the commit) stops the whole tick as "
        "before. Expected rejections (a refused transition of a command, a rejected command, "
        "an intake error) are rejected with a reason and pause nothing. A collector failure "
        "for one contribution skips that contribution for the tick with no state change and "
        "no pause, and the report records it. Stop commands are still applied first; when "
        "applying one fails, the contribution is treated as errored and nothing is launched "
        "for it in that tick.",
        ("development.waiting_ci", "development.waiting_ci+paused", "development.agent_running",
         "development.fix_needed+paused", "development.fix_needed"),
        edges=(("development.waiting_ci", "pause_on_processing_error"),
               ("development.agent_running", "pause_on_processing_error"),
               ("development.waiting_ci+paused", "resume_pause"),
               ("development.fix_needed+paused", "resume_pause")),
        highlighted=(("development.waiting_ci", "pause_on_processing_error"),
                     ("development.agent_running", "pause_on_processing_error")),
    ),
    Item(
        "Development on the development branch, upstreaming from a reviewed upstream branch",
        "Which branches development and the upstream PR use, whether the development PR is "
        "closed at submission, and how the upstream PR follows the project's pull request "
        "template, contributing instructions, commit conventions, and reviewers.",
        "Development happens on the development branch: fork provisioning creates it from the base, and "
        "a worker task and its push, the development PR, its CI, and head observation use it. It "
        "is never changed for upstreaming, and the development PR is never closed. "
        "`submit_upstream` leads to `handoff.preparing`, where `request_submission_rewrite` "
        "allocates an uncredentialed rewrite task. The rewrite reshapes "
        "the non-debug commits of the approved series after the plan's measured commit "
        "conventions (squashing only where the contributing instructions or "
        "reviewers require it) and writes the upstream PR title and description after the pull "
        "request template and contributing instructions, which take precedence over the "
        "pipeline's instructions for content and style. Trusted code checks every commit, the "
        "same final tree, the attribution trailers, the measurable rules, and the template's "
        "required sections, and that the worker's review loop left no P0 finding open: "
        "`accept_submission_rewrite` records the accepted rewrite in `handoff.preparing`, which "
        "makes the upstream branch due: the controller "
        "creates the upstream branch from the rewritten series or replaces it under a lease, never while "
        "an upstream PR is open from it (`require_branch_intervention`). The worker reviewed "
        "the series and text in the same run with fresh reviewers (the review loop of "
        "`pi-subagents`) against the template, the contributing instructions, the commit "
        "conventions, and the reviewers' expectations. A failed rewrite check or a P0 finding "
        "left open (`reject_submission_rewrite`) returns "
        "to development with the reasons as pending feedback and posts nothing; a Result that "
        "is not usable is a task retry (`allocate_task_retry`, `exhaust_failed_tasks`), not a "
        "verdict. A rewrite whose artifact expires before the upstream branch is built "
        "(`expire_submission_rewrite`) is cleared, which makes the rewrite due again. CI runs on the clean head of "
        "the upstream branch as before, the package names the upstream branch and the reviewed title and "
        "description, and verification, reminders, and the retraction refer to the upstream branch. A "
        "retraction leaves the upstream branch as it is.",
        ("handoff.awaiting_submission", "handoff.preparing", "development.fix_needed"),
        edges=(("handoff.awaiting_submission", "submit_upstream"),
               ("handoff.preparing", "request_submission_rewrite"),
               ("handoff.preparing", "accept_submission_rewrite"),
               ("handoff.preparing", "reject_submission_rewrite")),
        highlighted=(("handoff.preparing", "request_submission_rewrite"),
                     ("handoff.preparing", "accept_submission_rewrite"),
                     ("handoff.preparing", "reject_submission_rewrite")),
    ),
    Item(
        "When the upstream branch may not be written",
        "Which states of the fork keep the build of the upstream branch from writing it.",
        "`require_branch_intervention` applies when a pull request is open from the upstream branch, "
        "upstream or in the fork, when the development branch is missing on the fork, or when the "
        "record's development branch is not `riscv64-dev`: the upstream branch is not written, the "
        "reason is recorded, and a human resolves it and resumes (`resume_handoff`).",
        ("handoff.preparing", "handoff.waiting_human"),
        edges=(("handoff.preparing", "require_branch_intervention"),
               ("handoff.waiting_human", "resume_handoff")),
        highlighted=(("handoff.preparing", "require_branch_intervention"),),
    ),
    Item(
        "CI on a clean head of the upstream branch that has no pull request",
        "How CI runs on a rebuilt upstream branch head that has another tree than the candidate head, "
        "and what happens when it never runs.",
        "The build of the upstream branch (`confirm_clean_head`) dispatches the project's required CI "
        "workflow on the upstream branch when the workflow, read as data at the clean head, accepts "
        "`workflow_dispatch` with no required input, and reads its run back by head; the fork "
        "token of the effect carries `actions: write` on the one fork for it. `confirm_clean_head` records when "
        "the wait for CI began (`clean_head_ci_since`). `require_clean_head_ci` leads from "
        "`handoff.preparing` to `handoff.waiting_human` with the pending action "
        "`clean_head_ci_missing` at once when no run exists and the workflow cannot be "
        "dispatched, and in any case when CI is not complete 12 hours after the wait began; "
        "reminders apply, and `resume_handoff` returns to `handoff.preparing`, where CI on the "
        "clean head is observed again and the wait starts again. The wait also starts again when "
        "CI is started again: on `rerun_interrupted_ci` and on `resume_handoff` from the human wait.",
        ("handoff.preparing", "handoff.waiting_human"),
        edges=(("handoff.preparing", "confirm_clean_head"),
               ("handoff.preparing", "require_clean_head_ci"),
               ("handoff.waiting_human", "resume_handoff")),
        highlighted=(("handoff.preparing", "require_clean_head_ci"),
                     ("handoff.waiting_human", "resume_handoff")),
    ),
    Item(
        "Head change while a development task is due",
        "`development.fix_needed` had no row for a fork head that moved while a task was due, so "
        "no task could be requested for the recorded head and nothing recorded the new one.",
        "A head change in `development.fix_needed` takes `record_head_change` to "
        "`development.waiting_ci`: the new head is recorded, the revision is bumped, the rerun "
        "counts start again, and CI is awaited for the new head. The pending feedback is kept, "
        "and `return_for_feedback` makes a task due again once CI passes on the new head.",
        ("development.fix_needed", "development.waiting_ci"),
        edges=(("development.fix_needed", "record_head_change"),),
        highlighted=(("development.fix_needed", "record_head_change"),),
    ),
    Item(
        "Projects of any language",
        "Whether planning and development serve projects other than Python wheels.",
        "They do: a project in any language (Go, Rust, C or C++, Java, JavaScript, Python, or "
        "another) is planned and developed for riscv64 on its own build, test, and release "
        "tooling, and Python wheels are one case among others. A plan of schema version 3 "
        "records the project (languages, build systems, build and test, release channels with "
        "their riscv64 status, and the riscv64 toolchain); stored plans of versions 1 and 2 "
        "stay readable. The path coverage areas and the admission classes keep their names "
        "with a language-neutral meaning. A decision close is still confirmed from PyPI only, "
        "and each PyPI project must name the upstream repository.",
        ("planning.agent_running", "development.fix_needed", "parked.idle", "closed.idle"),
        edges=(("planning.agent_running", "admit_development"),
               ("planning.agent_running", "park_planning"),
               ("planning.agent_running", "close_planning"),),
        highlighted=(("planning.agent_running", "close_planning"),),
    ),
    Item(
        "A parked contribution restarts with refresh",
        "Which command starts a new generation from `parked.idle`.",
        "In `parked.idle` the clean restart (`restart_generation`) and its admission override "
        "are requested with `/upstreaming refresh`, also while paused, and the new generation "
        "then stays paused until a resume. `/upstreaming resume` there only ends a pause; on a "
        "contribution that is not paused it is rejected with a reply that names the refresh "
        "form, and `class` and `paths` on a resume are rejected with the refresh form of the "
        "override. A state of kind `generation_end` has a refresh exit and no resume row.",
        ("parked.idle", "queued.idle", "closed.idle"),
        edges=(("parked.idle", "restart_generation"),
               ("parked.idle", "abandon")),
        highlighted=(("parked.idle", "restart_generation"),),
    ),
    Item(
        "Interrupted CI on the clean head",
        "How CI on the clean head is read, and what reruns a job that was cancelled or lost "
        "its runner in `handoff.preparing`.",
        "CI on the clean head is read with lost runners classified. A required job that was "
        "cancelled or lost its runner, with no job failed on its own, takes "
        "`rerun_interrupted_ci`, which records the rerun the record asks for (`ci_rerun`: the "
        "runs on the head they are on, the upstream branch at the clean head, or the "
        "development branch at the approved candidate head whose tree it has). The next pass "
        "of the controller requests it with a token of the destination App for the one fork "
        "and reads the new run attempts back (`ci_rerun_recorded`, beside the table); "
        "`exhaust_test_reruns` waits for a human with `ci_interrupted` once "
        "`test_reruns` is spent. The stale fence of the rerun is that the upstream "
        "branch still resolves to the clean head. Interrupted CI takes a row before the "
        "bounded wait, which applies only when no row could be taken; `rerun_interrupted_ci` "
        "and `resume_handoff` start that wait again (`clean_head_ci_since`), so one incident never "
        "needs two human resumes. Passing CI while a recorded rerun is still to be requested "
        "keeps the wait. An executed blocking failure still takes `return_for_repair`. The "
        "rerun counts stay keyed on the fork head, which `confirm_clean_head` starts again.",
        ("handoff.preparing", "handoff.waiting_human"),
        edges=(("handoff.preparing", "rerun_interrupted_ci"),
               ("handoff.preparing", "exhaust_test_reruns"),
               ("handoff.waiting_human", "resume_handoff")),
        highlighted=(("handoff.preparing", "rerun_interrupted_ci"),
                     ("handoff.preparing", "exhaust_test_reruns"),
                     ("handoff.waiting_human", "resume_handoff")),
    ),
    Item(
        "Reports of every attempt and the history every task carries",
        "What a worker or a planner knows of the work before it.",
        "The owner asked that \"the report generated by a successful worker must be fed to "
        "subsequent runs of the worker\", \"so that it remembers everything that was tried "
        "before, so it doesn't flip flop\", and later decided that the report of a failed "
        "worker is kept too: \"every task, planning included, receives everything known about "
        "earlier attempts\". Every patch, repair, revision and submission rewrite "
        "task returns a report (`schemas/worker_report.schema.json`, at most 32 KiB, a limit "
        "the worker is told); a task whose payload carries a history and returns an otherwise "
        "acceptable Result without a valid report is rejected by the trusted gate "
        "(`reject_patch_proposal`, or a task without a usable Result at submission), while a "
        "blocked Result stays `worker_blocked` whatever its report. The report "
        "is stored as `worker_report` evidence whatever row folds the Result, with the patch "
        "of the attempt: the pushed commit range, or the proposal and its series, cut to "
        "64 KiB, when nothing was pushed. Seven rows fold a Result the pipeline acts on: "
        "`record_pushed_patch`, `record_pushed_revision`, "
        "`accept_submission_rewrite`, the two accepted "
        "no-change rows `request_ci_rerun` and `require_reviewer_answer`, and the two rows of "
        "a pushed head that failed a check made after the push, `reject_pushed_patch` and "
        "`reject_pushed_revision`, whose head is on the branch. An accepting row never "
        "drops the report of a task that carries a history: the reconciler checks the bytes "
        "the gate checked, and a report it cannot store pauses the contribution instead of "
        "folding the Result without it. A worker counts as "
        "successful when its own Result is accepted, whatever CI says afterwards: \"if the CI "
        "fails after a worker pass, the report from the worker should absolutely be used\", so "
        "the CI entry of the history names the report of the head it ran on. "
        "Every other fold (a rejected, stale or blocked proposal, a question, a Result that "
        "is not usable, a failed rewrite, a late Result) stores the report too, with the stage "
        "and reason the Result was not accepted, and never fails over it: nothing accepted "
        "that report, so one that is missing or invalid is replaced by a line that says so. "
        "Planning writes no report: the plan is its report, every plan is kept as evidence, "
        "and a rejected plan is recorded with the reason of its rejection. When a history is "
        "built, the end of the log of each failing job of the newest failing CI runs is read "
        "and stored as `ci_log` evidence, 12 KiB per job. When a task is allocated, the tick "
        "records its history "
        "(`work_history` evidence, derived from the task id, validated against "
        "`schemas/work_history.schema.json`) in the same commit: every version of everything "
        "said and done on the tracking issue and the pull requests, every plan, and one "
        "chronological timeline of every report with its "
        "patch, the CI runs with the output of their failing jobs "
        "and the reviews that followed, and the submission verdicts, all generations included, "
        "so the planner of a `/upstreaming refresh` starts from everything known before it. "
        "The document has no size bound: nothing is condensed, folded or left out to make it "
        "fit. The head a report left is the head its row records, the one the controller "
        "read on the branch. The full record of each entry is its evidence file in "
        "`.state/evidence/`, which the planner and the worker read in the checkout of the "
        "control repository their run works in, as `skills/reading-state/SKILL.md` "
        "describes. The task file of the task "
        "(`task` evidence, committed with it) names the history by SHA-256, the run of the "
        "task is "
        "launched with the evidence id of the task file, and a trusted pre-agent step reads "
        "both at the commit the run runs and verifies them; the "
        "run of a task is not launched until its history and task file are committed, which "
        "charges nothing, and a task still without them two hours after its request is "
        "reported with an alert; the tick that records a late history or task file launches "
        "the run. No record field changes.",
        ("development.agent_running", "development.waiting_ci", "handoff.preparing"),
        edges=(("development.agent_running", "record_pushed_patch"),
               ("development.agent_running", "request_ci_rerun"),
               ("handoff.preparing", "accept_submission_rewrite")),
        highlighted=(("development.agent_running", "record_pushed_patch"),
                     ("handoff.preparing", "accept_submission_rewrite")),
    ),
    Item(
        "Human steering and the conversation ledger",
        "How the owner steers the workers and the planner, and what of the conversation a "
        "task receives.",
        "The owner asked that \"every user's comment must also be included (tracking issue "
        "description/comments, pr reviews/comments, etc.), to allow the user to stir the work "
        "of the worker\", that \"the tracking issue's description must of course be "
        "included in the planning prompt\", and later that every comment and review on the "
        "tracking issue, the development PR and the upstream PR be stored, so that the "
        "history is a full ledger of what a worker could take into account, the worker "
        "deciding what to use and what to answer. On every tick, for every contribution that "
        "is not ended, every page of every list of the three places is read (the "
        "descriptions, the comments, the reviews of every state, the inline review comments "
        "with their lines and `diff_hunk`, and the timeline events: force-pushes, commits, "
        "labels, review requests, renames, closes and merges), through the HTTP cache, and "
        "recorded as `conversation` evidence, whoever wrote it, an empty body included, with "
        "its full text. Every task, planning included, receives it in its history, whose "
        "format is `schemas/work_history.schema.json`; the field reference of the "
        "`reading-state` skill is generated from it. Only accounts in the command authority "
        "steer, and the worker answers only their items on the development PR. The REST API "
        "does not name the editor of a text. On the control repository and the fork, whose "
        "write access is part of the authority's trust, an edited description, comment or "
        "review steers. On the upstream PR, where maintainers outside the authority can edit "
        "it, an edited authority comment or a new version of an authority review or "
        "description is recorded as an unverified edit and never steers; the version "
        "recorded before the edit still does. The ledger is append-only (an edit is a new "
        "version naming the one it supersedes; a deleted item is recorded again as deleted), "
        "never fires a row, never sets `review_scope_extension` or `scope_grant`, and can never "
        "widen allowed paths, operations or credentials: only the fields of a resume command "
        "grant a scope (see \"A scope grant comes with the resume\"). The review feedback that starts a task is decided "
        "from the same items. The frozen intake description stays the request identity and "
        "the plan's digest. All of this text is untrusted: redacted, never rendered on the "
        "tracking issue or the status page, and given to agents as a data file separate from "
        "their instructions. If GitHub cannot be read for it, the task is allocated and its "
        "history waits: its run is not launched and later ticks read again, and once the "
        "task has waited an hour from its committed request the lists that still fail are "
        "read without, with an alert. A list GitHub answers as gone or not accessible (404, "
        "410 or 451) is named as unreadable in the history at once, which no retry would "
        "change.",
        ("development.fix_needed", "development.agent_running", "planning.idle",
         "planning.agent_running"),
        edges=(("development.fix_needed", "request_patch"),
               ("development.fix_needed", "request_repair"),
               ("planning.idle", "dispatch_planning")),
        highlighted=(("development.fix_needed", "request_repair"),
                     ("planning.idle", "dispatch_planning")),
    ),
    Item(
        "A scope grant comes with the resume",
        "How the owner lets the next task change a file outside its scope, or rewrite the "
        "history of the upstream PR, when the worker asks.",
        "A worker asked about a maintainer's request to change a file outside the admitted "
        "scope (the generator input of a generated workflow file), and the owner answered on "
        "the tracking issue, allowing that file and a rewrite. The answer reached the next task "
        "as steering only, and the task could not act on it: the ledger widens nothing, and "
        "`review_scope_extension` comes only from review feedback of the command authority on "
        "a PR. The owner's grant is now given with the command that resumes: "
        "`/upstreaming resume revision=N paths=FILE,FILE operations=rewrite`, on the resume "
        "that requests a write task (`resume_development`, `resume_upstream_revision`), and "
        "recorded as `scope_grant` with the command, the actor and the revision. Only fields of "
        "a command of the command authority set it, never the text of any comment, so the "
        "rule that text informs and never widens stays whole. The paths are exact and safe "
        "and keep the scope within 64; the operations are added to the task's own. The grant "
        "applies to every write task until a resume names the fields again or a new "
        "generation starts, so a retried or later revision keeps it, and the files a pushed "
        "patch changes join the admitted scope as every admitted extension does. It is "
        "offered on the question entry beside the plain resume.",
        ("development.waiting_human", "development.fix_needed",
         "upstream_review.waiting_human", "upstream_review.fix_needed"),
        edges=(("development.waiting_human", "resume_development"),
               ("upstream_review.waiting_human", "resume_upstream_revision")),
        highlighted=(("development.waiting_human", "resume_development"),
                     ("upstream_review.waiting_human", "resume_upstream_revision")),
    ),
    Item(
        "The task identity has no pre-identity reading",
        "Whether a task payload that names neither `generation` nor `dedupe_key`, or "
        "a requested task recorded without a generation, is still read as generation 0.",
        "No. A task payload names its identity only with an integer `generation` and a string "
        "`dedupe_key`; one that lacks either, also one that names neither, names no task "
        "identity in any generation. Its Result is late and takes `record_late_effect`, and "
        "the final check before a fork write refuses its write as stale. A requested task whose recorded generation "
        "is absent or not the record's is never dispatched and matches no Result; the field "
        "migration carries a task recorded without a generation as generation 0. The task such "
        "a Result leaves requested is terminal without a usable Result and is answered by "
        "`allocate_task_retry` within `failed_tasks` and `task_total`, then "
        "`exhaust_failed_tasks` to the human wait of the phase. This completes decision 2 "
        "(the generation fence) and decision 19 (late Results): a Result that differs in the "
        "generation, the revision, or the task id is never folded.",
        ("development.agent_running", "development.waiting_human"),
        edges=(("development.agent_running", "record_late_effect"),
               ("development.agent_running", "allocate_task_retry"),
               ("development.agent_running", "exhaust_failed_tasks")),
        highlighted=(("development.agent_running", "record_late_effect"),
                     ("development.agent_running", "allocate_task_retry")),
    ),
    Item(
        "The review fences are effects of the review row",
        "Whether the processed review and comment ids of a recorded review are written beside "
        "`record_actionable_review`, as a separate write of the collector, while "
        "`record_explanation` lists them among its effects.",
        "The row sets them. Every `record_actionable_review` row (at the submission gate, in "
        "`development.waiting_ci`, `development.fix_needed`, and `upstream_review.waiting_ci_or_review`) "
        "sets `processed_review_ids`, `processed_review_comment_ids`, and "
        "`processed_pr_conversation_comment_ids` with the pending feedback, as every "
        "`record_explanation` row does, and the collector writes nothing beside it: the record "
        "is written once, by the engine, and a caller that does not give the fences is refused. "
        "A row the engine refuses leaves the comments unfenced, so they are read again by the "
        "next tick. The check reports a review or explanation row that does not set the three "
        "fences. No state, verb, budget, or record field changes.",
        ("development.waiting_ci", "development.fix_needed"),
        edges=(("development.waiting_ci", "record_actionable_review"),
               ("development.fix_needed", "record_actionable_review")),
        highlighted=(("development.waiting_ci", "record_actionable_review"),
                     ("development.fix_needed", "record_actionable_review")),
    ),
    Item(
        "The scope guard of a readmission",
        "Whether a refreshed develop plan whose patch scope is incomplete (coverage the scope "
        "omits, no admission class, or no scope paths) returns to the recorded fork.",
        "No. One row, `admit_development`, admits a first and a refreshed plan, with the "
        "guard \"the admitted scope names an admission class and 1 to 64 safe `scope_paths`, "
        "and a plan's own scope matches every path of its `path_coverage`\". A refreshed plan "
        "whose scope is incomplete takes `reject_plan`, which charges `failed_tasks` and "
        "keeps the refresh, the fork, and any override, so a new planning run is due; once "
        "the attempts are spent `exhaust_failed_tasks` waits for a human, with "
        "reminders. The next complete plan returns to the recorded fork. An admission "
        "override keeps its reading. The check reports an admission without the guard. This "
        "completes O24 and decision 12: no patch task is requested without a checked scope.",
        ("planning.agent_running", "development.fix_needed", "planning.idle"),
        edges=(("planning.agent_running", "admit_development"),
               ("planning.agent_running", "reject_plan"),),
        highlighted=(("planning.agent_running", "admit_development"),
               ("planning.agent_running", "reject_plan"),),
    ),
    Item(
        "An identity change while paused",
        "What an upstream identity change observed while the contribution is already paused "
        "does, given that `pause_on_identity_change` is guarded by `not paused`.",
        "Nothing is set: the pause keeps its reason and who set it, a human or the "
        "controller. No task is selected for the contribution while the identity differs, "
        "also in the tick that consumes its resume, so a resume never lets a task run against "
        "another repository; the first tick after the resume takes `pause_on_identity_change`, "
        "with `paused_by` `controller` and `paused_reason` `upstream_identity_changed`. No "
        "row, state, or record field changes.",
        ("development.waiting_ci", "development.waiting_ci+paused"),
        edges=(("development.waiting_ci", "pause_on_identity_change"),
               ("development.waiting_ci+paused", "resume_pause")),
        highlighted=(("development.waiting_ci", "pause_on_identity_change"),),
    ),
    Item(
        "Reminders across a pause",
        "How the reminder interval is counted, and what a pause does to it.",
        "The interval is counted in whole business days from the exact time of the request "
        "or of the last reminder; a day counts when it ends on a weekday in UTC, whatever "
        "offset the times carry, and every pending action of a state of kind `gate`, "
        "`human_wait`, or `locked` gets reminders. A pause posts nothing but does not restart "
        "the interval: a reminder that came due during the pause is posted in the tick that "
        "ends it, after the resume, and names the new revision; the next one is due a full "
        "interval after it. A stale resume clears the pending action, so no reminder follows "
        "it. No row, state, or record field changes.",
        ("handoff.awaiting_submission",),
        edges=(("handoff.awaiting_submission", "record_reminder"),),
        highlighted=(("handoff.awaiting_submission", "record_reminder"),),
    ),
    Item(
        "A resume with nothing to resume",
        "What `/upstreaming resume` answers on a contribution that is not paused and not in "
        "a human wait.",
        "`not paused` in every state that is not a human wait, `parked.idle`, or an end "
        "state, the submission gate and the locked upstream-PR wait among them. In "
        "`parked.idle` the reply gives the refresh form that starts a new generation. In "
        "`closed.idle` and `released.idle` the reply states that the contribution has ended "
        "and no command resumes it, and that nothing was changed, instead of calling an ended "
        "contribution active. No row, state, or record field changes.",
        ("parked.idle", "closed.idle"),
        edges=(("parked.idle", "abandon"),),
        highlighted=(("parked.idle", "abandon"),),
    ),
    Item(
        "A contribution that ends while paused",
        "Whether a contribution that is paused stays paused when it ends.",
        "Every row that ends a contribution (`abandon`, `withdraw_request`, `close_planning`, "
        "`verify_release`) clears `paused`, `paused_at`, `paused_reason`, and `paused_by`, so "
        "an ended contribution is never shown as paused and no resume is offered for it; "
        "`lifecycle check` verifies this. `abandon` is accepted while paused and ends the "
        "pause; `terminal_reason` is `abandoned` and the reason the human gave is kept in the "
        "event only. A record that is paused and ended all the same, which no row produces, "
        "has the flag cleared by a resume (`resume_pause`) and nothing else.",
        ("parked.idle+paused", "closed.idle"),
        edges=(("parked.idle+paused", "abandon"),),
        highlighted=(("parked.idle+paused", "abandon"),),
    ),
    Item(
        "Commands of a contribution a tick leaves out",
        "What happens to the commands of a contribution that a tick does not process.",
        "Staging is all or nothing per contribution. When a collector failure or an "
        "unexpected error leaves a contribution out of a tick, every command on its tracking "
        "issue, `resume` included, stays unconsumed and without a reply; the tick report lists "
        "each as `deferred` (\"the contribution is not processed in this tick\"). The first tick "
        "that processes the contribution applies or rejects them, so nothing is lost and "
        "nothing is applied twice. An error in a contribution that is already stopped, or that "
        "the same tick would have created, is reported in the tick report "
        "(`controller.alerts`, `processing_errors`) and the workflow annotation only, with no "
        "event and no post on the tracking issue: `pause_on_processing_error` requires that "
        "the contribution is not paused and not ended, and a request without a committed "
        "record has nothing to pause. No row, state, or record field changes.",
        ("development.waiting_ci", "development.waiting_ci+paused"),
        edges=(("development.waiting_ci", "pause_on_processing_error"),
               ("development.waiting_ci+paused", "resume_pause")),
        highlighted=(("development.waiting_ci", "pause_on_processing_error"),),
    ),
    Item(
        "Which CI job a repair names",
        "Which job is the failing CI job of a head.",
        "The failing CI job is the first executed blocking job of the evidence at "
        "`last_ci_evidence_id` (for the head, or the clean head built from it) that did not "
        "succeed, leaving out the package publishing jobs that run without credentials; else the "
        "first job a `limitations` entry of that evidence names as failing the runner-label "
        "check; else none. It decides which row requests the task (`request_repair` or "
        "`request_patch`) and is named in event details; it decides no budget: every task is "
        "counted in the one `failed_tasks`, whatever job failed. No "
        "row, state, or record field changes.",
        ("development.fix_needed", "development.agent_running"),
        edges=(("development.fix_needed", "request_repair"),),
        highlighted=(("development.fix_needed", "request_repair"),),
    ),
    Item(
        "A fork head that moves while a task runs",
        "Whether a changed fork head is recorded while a task runs.",
        "No head row is added to the state that requests a task "
        "(`development.agent_running`): recording the head there would "
        "race the Result and need a second writer of `fork.head_sha`. The moved head heals "
        "without a human. A Result whose branch moved away (the branch head the controller "
        "reads is neither the head the task started from nor the head the Result names) "
        "takes `discard_stale_patch` to `development.fix_needed` and charges "
        "nothing; the observation that follows, in the same tick, takes `record_head_change` "
        "there before any task is requested. No row, state, or record field changes.",
        ("development.agent_running", "development.fix_needed", "development.waiting_ci"),
        edges=(("development.agent_running", "discard_stale_patch"),
               ("development.fix_needed", "record_head_change")),
        highlighted=(("development.agent_running", "discard_stale_patch"),
                     ("development.fix_needed", "record_head_change")),
    ),
    Item(
        "The counter a failed task recovery names",
        "Which counter `exhaust_failed_tasks` names for a task whose run ended without a usable "
        "Result when both of its budgets are spent.",
        "`pending_human_action.counter` names `task_total` when that budget is exhausted, also "
        "when `failed_tasks` is exhausted too, and `failed_tasks` otherwise. A resume starts "
        "exactly the counter the wait names; naming `task_total` is the only choice with which "
        "one resume makes a task possible again, since no task is requested while it is spent. "
        "No row, state, or record field changes.",
        ("development.agent_running", "development.waiting_human"),
        edges=(("development.agent_running", "exhaust_failed_tasks"),),
        highlighted=(("development.agent_running", "exhaust_failed_tasks"),),
    ),
    Item(
        "The counter an exhausted upstream revision names",
        "Which counter `exhaust_failed_tasks` names in upstream review when several revision "
        "budgets are spent at once.",
        "It names the first spent counter in the order `failed_tasks`, `task_total`, "
        "`failed_tasks` (the order of its guard), and its event lists every spent "
        "counter. The resume (`resume_upstream_revision`) starts only the named counter again, "
        "so with several spent the next tick waits again on the next one: one bounded human "
        "decision per budget.",
        ("upstream_review.fix_needed", "upstream_review.waiting_human"),
        edges=(("upstream_review.fix_needed", "exhaust_failed_tasks"),
               ("upstream_review.waiting_human", "resume_upstream_revision")),
        highlighted=(("upstream_review.fix_needed", "exhaust_failed_tasks"),),
    ),
    Item(
        "A human wait always names its pending action",
        "Whether a record in a state of kind `human_wait` may lack its pending action.",
        "It may not. Every row into a human wait sets `pending_human_action`, no row clears it "
        "there without setting it (`lifecycle check`), and `state validate` refuses a record "
        "in a human wait whose pending action is missing or has no kind. A wait for a human "
        "(`engine.waits_for_human`) is therefore any state of kind `gate`, `locked`, or "
        "`human_wait`: only the rows the table lists for it leave it, observation reads "
        "nothing where it has no observation row, and a Result that arrives there takes "
        "`record_late_effect`.",
        ("development.fix_needed", "development.waiting_human"),
        edges=(("development.fix_needed", "exhaust_task_total"),
               ("development.waiting_human", "resume_development")),
        highlighted=(("development.fix_needed", "exhaust_task_total"),),
    ),
    Item(
        "Where failed calls are counted, and when their exhaustion is taken",
        "Where the failed calls of the controller's remote effects and of fork provisioning "
        "are counted, and when the exhaustion row is taken.",
        "A failed call of a development PR, an upstream branch or a submission package is "
        "counted in `budget.github_calls`, beside the table, by the pass that made it "
        "(`github_call_failed`); the rows that open or confirm the effect and the resumes of "
        "its waits start the count again. Opening a development PR (`open_development_pr`) "
        "has no capacity guard. Fork provisioning is counted on its own: the controller does "
        "it in its own pass and counts the temporary failures in `budget.fork_provisioning` "
        "(`record_provisioning_failure`). `require_provisioning_intervention` is taken once "
        "that budget is exhausted (pending action `provisioning_exhausted`, counter "
        "`github_failures`), or at once on a definite failure (`provisioning_failed`, no "
        "counter), and never while the contribution is paused.",
        ("development.waiting_ci",
         "development.waiting_human",
         "queued.provisioning",
         "queued.waiting_human"),
        edges=(("development.waiting_ci", "open_development_pr"),
               ("queued.provisioning", "record_provisioning_failure"),
               ("queued.provisioning", "require_provisioning_intervention"),),
        highlighted=(("queued.provisioning", "require_provisioning_intervention"),),
    ),
    Item(
        "The resume of a provisioning wait",
        "What establishes \"the prerequisite is corrected\", and where the resume leads.",
        "The authorized human's `/upstreaming resume` is the statement that the prerequisite "
        "is corrected. The controller establishes it for every pending action the pipeline "
        "writes in `queued.waiting_human` (`provisioning_exhausted` with `github_failures`, "
        "`provisioning_failed`, and `base_branch_unavailable` and `upstream_unavailable` with "
        "`github_failures` or no counter); any other pending action establishes nothing, so the "
        "resume is refused and `park` remains. The resume returns to `queued.idle` with a new "
        "revision and starts the named counter again; the next passes take "
        "`begin_provisioning` and try again, reusing a fork or a branch an earlier pass "
        "created.",
        ("queued.waiting_human", "queued.idle", "queued.provisioning"),
        edges=(("queued.waiting_human", "resume_provisioning"),
               ("queued.idle", "begin_provisioning"),),
        highlighted=(("queued.waiting_human", "resume_provisioning"),),
    ),
    Item(
        "The outcome of a provisioning pass",
        "Which outcomes a provisioning pass reports, and what each does.",
        "A pass reports one outcome for the one request it worked on: `provisioned`, `failed` "
        "(a definite failure with a closed code: the repository at the fork's name is not the "
        "approved fork, the development branch is the one another contribution develops on, the "
        "upstream changed, or GitHub refused a write) or `temporary` (a failed read, a write "
        "that got no definite answer, or a fork GitHub has not finished creating; an App "
        "token that could not be minted is no outcome, it fails the controller run). The controller folds it only for a record in "
        "`queued.provisioning` at the revision and the base commit the outcome names, and "
        "`provisioned` only after its own read of the fork and the branch: `provisioned` "
        "takes `provision_fork`, `temporary` takes `record_provisioning_failure` or, once the "
        "budget is spent, `require_provisioning_intervention`, and `failed` takes "
        "`require_provisioning_intervention` at once. An outcome that matches no such record "
        "is reported and not folded. This completes "
        "decision 15.",
        ("queued.provisioning", "queued.waiting_human", "planning.idle"),
        edges=(("queued.provisioning", "provision_fork"),
               ("queued.provisioning", "record_provisioning_failure"),
               ("queued.provisioning", "require_provisioning_intervention"),),
        highlighted=(("queued.provisioning", "require_provisioning_intervention"),),
    ),
    Item(
        "CI evidence the record names but the store does not hold",
        "What a record whose `last_ci_evidence_id` names evidence missing from the store does.",
        "Evidence is never removed from the store. A record in a state where a task is "
        "allocated or its exhaustion decided, whose `last_ci_evidence_id` names missing "
        "evidence, is never deferred silently and never read as \"no failing job\": "
        "`decide.MissingEvidence` in step `task_selection` takes "
        "`pause_on_processing_error`, with the missing id in `paused_reason`. States that "
        "allocate no task (gates and waits, such as `handoff.awaiting_submission`) do not read "
        "it.",
        ("development.fix_needed", "development.fix_needed+paused"),
        edges=(("development.fix_needed", "pause_on_processing_error"),
               ("development.fix_needed+paused", "resume_pause")),
        highlighted=(("development.fix_needed", "pause_on_processing_error"),),
    ),
    Item(
        "What a park decided by the plan records",
        "What `park_planning` records besides the state, and what becomes of a recorded "
        "refresh.",
        "`park_planning` ends the generation without a revision bump, like every row into "
        "`parked.idle`. `previous_phase` is `planning`. `parked_reason` is the plan's "
        "rationale, bounded to 2000 characters, or \"the plan decided park\" when empty. It "
        "is worker text, stored as data and never rendered on the tracking issue or status "
        "page; the event carries only the decision and the evidence id. A recorded refresh, "
        "and the fork it began with, are kept: nothing reads them in `parked.idle`, and "
        "`restart_generation` resets them with the generation. This completes decisions 13 "
        "and 22.",
        ("planning.agent_running", "parked.idle", "queued.idle"),
        edges=(("planning.agent_running", "park_planning"),
               ("parked.idle", "restart_generation")),
        highlighted=(("planning.agent_running", "park_planning"),),
    ),
    Item(
        "An admission override that names only a class or only paths",
        "What a recorded admission override that names a class without paths, or paths "
        "without a class, does against the plan's decision.",
        "An override applies against a decision park only when it names a class and 1 to 64 "
        "safe paths. `/upstreaming refresh` refuses any other form "
        "(`decide.PARTIAL_OVERRIDE`), so only a record written before that refusal can "
        "hold a partial one. Such a record is neither admitted nor parked (the guard of "
        "`park_planning` is \"no admission_override recorded\"): the Result takes `reject_plan` "
        "within `failed_tasks`, with the override and the refresh kept, then "
        "`exhaust_failed_tasks` waits for a human. The exit from that wait is "
        "`/upstreaming park` followed by `/upstreaming refresh class=... paths=...`. With a "
        "decision develop the plan's class and paths are admitted and the override is cleared "
        "(event detail `admission_override_cleared`). With a decision close the override is "
        "not applied. This completes O11.",
        ("planning.agent_running",
         "planning.idle",
         "planning.waiting_human",
         "development.fix_needed",
         "parked.idle"),
        edges=(("planning.agent_running", "reject_plan"),
               ("planning.agent_running", "exhaust_failed_tasks"),
               ("planning.agent_running", "admit_development"),
               ("planning.agent_running", "park_planning"),),
        highlighted=(("planning.agent_running", "reject_plan"),),
    ),
    Item(
        "The scope an admission records",
        "How the scope guard of the admission is established, and which row writes "
        "`scope_coverage_complete`, which the reconciler wrote beside the row.",
        "The guard \"the admitted scope names an admission class and 1 to 64 safe "
        "`scope_paths`, and a plan's own scope matches every path of its `path_coverage`\" is "
        "established by `plan_gate.scope_problem`; a plan without `path_coverage` is "
        "incomplete. The admission sets `scope_coverage_complete` as an effect of the row, "
        "and `lifecycle check` reports an admission that does not. For an override the class "
        "and the paths are required and the coverage is recorded but does not refuse them. A "
        "record with `scope_coverage_complete` false gives its repair and revision task "
        "`legacy_scope_extension`, under which the scope check made after the push admits "
        "only exact, safe, additional paths.",
        ("planning.agent_running", "development.fix_needed", "planning.idle"),
        edges=(("planning.agent_running", "admit_development"),
               ("planning.agent_running", "reject_plan"),),
        highlighted=(("planning.agent_running", "admit_development"),),
    ),
    Item(
        "A worker outcome `proposal`",
        "What a worker Result whose status is `proposal` does.",
        "No trusted job writes the status `proposal` any more. A Result that "
        "still carries it (a run on older trusted code within the collection window) is "
        "folded as rejected in trusted validation: `reject_patch_proposal` in "
        "`development.agent_running` and `upstream_review.agent_running`, charging "
        "`failed_tasks`, with the pending feedback kept and nothing pushed. It is bounded by "
        "`failed_tasks`.",
        ("development.agent_running", "development.fix_needed"),
        edges=(("development.agent_running", "reject_patch_proposal"),),
        highlighted=(("development.agent_running", "reject_patch_proposal"),),
    ),
    Item(
        "A Result of a task of another phase",
        "Which Results are late although the record holds a task?",
        "Each phase requests its own task only (`tick.TASK_PHASE`): a planning task in "
        "`planning`, a patch task in `development`, a revision task in "
        "`upstream_review`, and the submission rewrite and review in `handoff`. A Result of a task "
        "the record holds whose task belongs to another phase takes `record_late_effect`, and so "
        "do a plan outside `planning`, any other Result in `planning`, and a submission Result "
        "outside `handoff`. The event "
        "names why (`late Result: <task> a task is not requested in the <phase> phase`, and so "
        "on). This completes decision 2.",
        ("development.agent_running",),
        edges=(("development.agent_running", "record_late_effect"),),
        highlighted=(("development.agent_running", "record_late_effect"),),
    ),
    Item(
        "What an accepted pushed patch adds to the admitted scope",
        "Which files of an accepted pushed patch join `scope_paths`?",
        "Only the pushed files that no admitted path matches (matched as the scope check made "
        "after the push matches them), once each and in order: the scope extension that check "
        "admitted, as exact paths, for a task backed by a human review or with "
        "`legacy_scope_extension`. Files an admitted glob already matches are not added, so a "
        "normal patch never overflows the bound of 64 paths (`common.SCOPE_PATHS_MAX`, "
        "which the record schema states for `scope_paths` and `admission_override.paths`, and "
        "every schema for the `changed_files` of one patch, since they become scope paths once "
        "it is accepted; a plan names at most 32). Every scope check matches with the same "
        "rule (`common.scope_covers`), and the extension is `common.widen_scope`. An extension "
        "that would leave the scope invalid (over 64 paths, or an unsafe path) is not "
        "recorded: the scope "
        "is kept, the event names it (`scope_extension_not_recorded`), and the Result is "
        "folded; a record without an admitted scope keeps none. The write stays beside "
        "`record_pushed_patch` and `record_pushed_revision` (`patch_pushed`), "
        "since a row that sets `scope_paths` bumps the revision and these rows keep it (the head "
        "change that follows is recorded by `record_head_change`).",
        ("development.agent_running", "development.waiting_ci"),
        edges=(("development.agent_running", "record_pushed_patch"),),
        highlighted=(("development.agent_running", "record_pushed_patch"),),
    ),
    Item(
        "A `no_change` report of a development task",
        "How is the worker's `no_change` report of a development task folded?",
        "As \"a failure not caused by the patch\": `request_ci_rerun` when the task carries no "
        "feedback (`active_task.feedback_evidence_ids` is empty; the task's `reason_ids` are "
        "not feedback) and `test_reruns` remains for the head, and `reject_patch_proposal` "
        "otherwise. The rerun row keeps the revision, so from the first rerun on the task id "
        "names the head's rerun count (`.rerun<n>`), and the repair task requested after a "
        "rerun is never the task whose Result asked for it. A blocked Result's rehearsal "
        "evidence is stored and named in the event and is never pending feedback. A rehearsal "
        "id that an older record still holds as pending feedback is answered like any "
        "feedback (`return_for_feedback` when CI passes, then a task that carries it, cleared "
        "when its pushed Result is accepted), so it heals without a migration. This completes the "
        "CI rerun decision.",
        ("development.agent_running", "development.waiting_ci", "development.fix_needed"),
        edges=(("development.agent_running", "request_ci_rerun"),
               ("development.agent_running", "reject_patch_proposal")),
        highlighted=(("development.agent_running", "request_ci_rerun"),),
    ),
    Item(
        "An allocation that names a spent task",
        "What happens when a row that keeps the revision allocates a task that already "
        "returned a Result or has a run?",
        "That task is \"the run of the task ended, or never started, without a usable "
        "Result\": the allocation row is taken, and then `allocate_task_retry` or "
        "`exhaust_failed_tasks` in the same tick. The allocation charges `task_total` (and its "
        "own budgets), and the fresh task charges `failed_tasks` and `task_total` again; the "
        "spent task is never launched again.",
        ("development.fix_needed", "development.agent_running", "development.waiting_human"),
        edges=(("development.fix_needed", "request_repair"),
               ("development.agent_running", "allocate_task_retry"),
               ("development.agent_running", "exhaust_failed_tasks")),
        highlighted=(("development.agent_running", "allocate_task_retry"),),
    ),
    Item(
        "A launch that shows no run",
        "How does the controller launch the run of a task, and what happens to a launch that "
        "never shows up as a run?",
        "The controller launches one planner or worker run per task with a plain "
        "`workflow_dispatch` whose inputs name the contribution, the task id, the revision and "
        "the evidence id of the task file. It records the launch beside the rows "
        "(`task_launched`, `active_task.launched_at`) in the state commit and launches the run "
        "after that commit; the run is named by the task id (`run-name`), so the controller "
        "finds it in the listing of the planner and worker runs, and its Result by its run "
        "id. A launched task whose run is not listed 30 minutes after the launch "
        "(`lifecycle.TASK_RUN_START_MINUTES`) is a task whose run never started: it is "
        "recovered like a run that ended without a usable Result, by `allocate_task_retry` "
        "within `failed_tasks` and `task_total`, and by `exhaust_failed_tasks` once they are "
        "spent. There is no separate launch budget.",
        ("development.agent_running", "development.waiting_human"),
        edges=(("development.agent_running", "allocate_task_retry"),
               ("development.agent_running", "exhaust_failed_tasks")),
        highlighted=(("development.agent_running", "allocate_task_retry"),),
    ),
    Item(
        "A failure of the pipeline before the agent is not charged to the task",
        "What happens to a task whose run failed before its agent ran, for a step that "
        "does not depend on the contribution?",
        "The failure is the pipeline's, not the task's, so none of the budgets of the task is "
        "charged. A run is such a failure when it concluded `failure` and its `activation` job "
        "failed, or its `agent` job failed in a step while the step `Execute Pi CLI` was "
        "skipped and the first failed step is not one that reads the contribution (the checkout "
        "of its fork or of the upstream project, the task and its history, the "
        "reproduction image). A cancelled or timed-out run, a lost runner, a failed agent and a "
        "failed contribution step are the task's. The failure carries the version of the "
        "pipeline code the run ran, the one the controller resumes its own stop at. While that "
        "is the version running now, the task is held: nothing is launched, staged or "
        "charged, and an alert and a warning say why. A transient failure heals by itself: the "
        "task is launched again free by the first controller run after 30 minutes, 2 hours and "
        "8 hours at one version of the code, and then stays held. Once the pipeline code changes, or a "
        "human launches the controller, the task takes `reallocate_after_pipeline_failure`, "
        "which allocates a fresh task at the next revision and charges nothing, so "
        "`failed_tasks`, `task_total` and the attempts counted so far are unchanged. "
        "`allocate_task_retry` and `exhaust_failed_tasks` are refused for such a failure. The "
        "record stays in its state instead of pausing: a pause clears the task, and its "
        "resume would charge the repair again.",
        ("development.agent_running",),
        edges=(("development.agent_running", "allocate_task_retry"),
               ("development.agent_running", "reallocate_after_pipeline_failure")),
        highlighted=(("development.agent_running", "reallocate_after_pipeline_failure"),),
    ),
    Item(
        "A review observed with a CI failure while CI is awaited",
        "In `development.waiting_ci`, which row applies when an actionable review and an "
        "executed CI failure on the exact head are observed in the same tick?",
        "The failure first, as at the submission gate (O20): `record_ci_failure` is taken, and "
        "the review is recorded in the same observation by `record_actionable_review` in "
        "`development.fix_needed`, so the repair task carries the failing job and the review "
        "(`request_repair` charges `failed_tasks` for the failing job). "
        "`record_actionable_review` in `development.waiting_ci` is guarded by \"no executed "
        "blocking failure on the exact head\", exclusive with the guard of `record_ci_failure`, "
        "which `lifecycle check` verifies; a review observed while CI is pending, passed, "
        "interrupted, or behind a confirmed rerun takes it alone, and nothing else is decided "
        "from CI in that observation. This completes O20.",
        ("development.waiting_ci", "development.fix_needed", "development.agent_running"),
        edges=(("development.waiting_ci", "record_ci_failure"),
               ("development.waiting_ci", "record_actionable_review"),
               ("development.fix_needed", "record_actionable_review"),
               ("development.fix_needed", "request_repair")),
        highlighted=(("development.waiting_ci", "record_ci_failure"),
                     ("development.fix_needed", "record_actionable_review")),
    ),
    Item(
        "What an executed blocking failure is",
        "Whether a required job that was cancelled, skipped, or lost its runner is a CI "
        "failure when the project's contract names a runner label.",
        "No. An executed blocking failure is a blocking job that executed without success, or an "
        "executed required job that ran on a runner without the contract's runner label. The "
        "runner-label check counts only for a job that executed: a job that was cancelled, "
        "skipped, or lost its runner did not execute, so it is never a failure, with or without "
        "a label contract. In development a runner-lost job takes `rerun_interrupted_ci` within "
        "`test_reruns`, a cancelled job takes `record_ci_cancelled` (see \"A cancelled job in development\"), and a skipped job waits. "
        "An executed job on the wrong runner "
        "stays a failure (`record_ci_failure`, `return_for_repair`), so a repair fixes the "
        "workflow's runner.",
        ("development.waiting_ci", "development.fix_needed"),
        edges=(("development.waiting_ci", "record_ci_failure"),
               ("development.waiting_ci", "record_ci_cancelled"),
               ("development.waiting_ci", "rerun_interrupted_ci")),
        highlighted=(("development.waiting_ci", "record_ci_failure"),
                     ("development.waiting_ci", "rerun_interrupted_ci")),
    ),
    Item(
        "A cancelled job in development",
        "Whether a required job that GitHub cancelled is rerun by the collector, or is a "
        "failure for the repair worker, and which cancels count at all.",
        "In development it is a failure for the repair worker. The collector reads the "
        "annotations of each cancelled job and records the cause of the cancel in the CI "
        "evidence (`cancel_cause`): the fail-fast strategy of its matrix, a concurrency group, "
        "a runner GitHub does not offer, no runner that took it, or `unknown`. A job the "
        "fail-fast strategy or a concurrency group cancelled is no outcome, like a skipped job, "
        "in every phase: the failure that set off the fail-fast is the one the repair names. "
        "Any other cancel of a required job, with no executed blocking failure, takes "
        "`record_ci_cancelled` to `development.fix_needed`, and `request_repair` names the "
        "cancelled job; the history of the task lists the cancelled jobs, their causes and "
        "the runner labels they asked for. No log is read for them. The worker disables on "
        "the fork, in a `{debug}` commit, the jobs that got no runner, fixes a cancel the "
        "series causes, or reports a failure not caused by the patch, which reruns the jobs "
        "(`request_ci_rerun`). Rerunning such jobs from the collector waited for runners "
        "that never came, and then for a human. Only a job that lost its runner is rerun by "
        "the collector in development (`rerun_interrupted_ci`). The submission gate reads the "
        "same development head, and CI can start again there when the controller enables a "
        "workflow, so a cancel takes the same row from the gate. The clean head and upstream "
        "review read CI as before: their CI comes from the series without its `{debug}` "
        "commits, which a repair cannot change.",
        ("development.waiting_ci", "handoff.awaiting_submission", "development.fix_needed", "development.agent_running"),
        edges=(("development.waiting_ci", "record_ci_cancelled"),
               ("development.waiting_ci", "record_ci_failure"),
               ("development.waiting_ci", "rerun_interrupted_ci"),
               ("handoff.awaiting_submission", "record_ci_cancelled"),
               ("development.fix_needed", "request_repair"),
               ("development.agent_running", "request_ci_rerun")),
        highlighted=(("development.waiting_ci", "record_ci_cancelled"),
                     ("handoff.awaiting_submission", "record_ci_cancelled"),
                     ("development.fix_needed", "request_repair")),
    ),
    Item(
        "A closed development PR",
        "Whether a closed or merged development PR still matches the record.",
        "It does not. The observation of `development.waiting_ci` reads the development PR "
        "and takes `record_pr_mismatch` to `development.waiting_human` "
        "(`development_pr_mismatch`, with reminders) when it is closed, because "
        "`pull_request`-triggered CI would never run for later heads. The CI bootstrap closes "
        "and reopens the PR within one effect of the controller's pass, before the "
        "observation of that run reads it. The pipeline reopens no other closed PR: a human reopens it and "
        "posts `/upstreaming resume` (`resume_development`).",
        ("development.waiting_ci", "development.waiting_human", "development.fix_needed"),
        edges=(("development.waiting_ci", "record_pr_mismatch"),
               ("development.waiting_human", "resume_development")),
        highlighted=(("development.waiting_ci", "record_pr_mismatch"),),
    ),
    Item(
        "The rows that wait for the development PR of a published head",
        "Which rows wait while a head on the development branch has no development PR.",
        "The task allocations of `development.fix_needed` (`request_patch`, `request_repair`) "
        "and `exhaust_failed_tasks` carry the guard \"no published head awaits its "
        "development PR\": the PR is opened first, by `open_development_pr`. The rows of "
        "`development.waiting_ci` that act on passing CI need no such guard, since the state "
        "requires a recorded development PR; `nominate_for_handoff` and `return_for_feedback` "
        "(also for unmet series requirements) are guarded by \"no requested task\". Rows that "
        "reallocate a task (task recovery) do not wait.",
        ("development.waiting_ci", "development.fix_needed", "development.agent_running",
         "upstream_review.fix_needed", "upstream_review.agent_running",
         "handoff.awaiting_submission"),
        edges=(("development.waiting_ci", "nominate_for_handoff"),
               ("development.waiting_ci", "return_for_feedback"),
               ("development.fix_needed", "request_patch"),
               ("development.fix_needed", "request_repair"),
               ("upstream_review.fix_needed", "request_upstream_revision"),
               ("upstream_review.fix_needed", "request_review_revision")),
        highlighted=(("development.waiting_ci", "nominate_for_handoff"),
                     ("development.fix_needed", "request_patch")),
    ),
    Item(
        "A task held where no row folds a Result",
        "What happens to a Result of a task the record holds in a state without a row that "
        "folds a Result.",
        "It is late. Only a state with a Result row folds a Result; a task a record holds in any "
        "other state (for example `development.fix_needed`) has no row for its Result, which "
        "takes `record_late_effect`: the artifact is marked processed once and the state, the "
        "task, and the budgets are kept. No row produces such a record. This completes the "
        "decision on late Results.",
        ("development.fix_needed",),
        edges=(("development.fix_needed", "record_late_effect"),),
        highlighted=(("development.fix_needed", "record_late_effect"),),
    ),
    Item(
        "What `submit_upstream` records",
        "What the approval of the submission records, and when the rewrite task is allocated.",
        "`submit_upstream` records `handoff_approval` (command, actor, exact revision and head, "
        "and `evidence_ids`: the CI evidence, then the plan the approval saw) and clears the "
        "pending action. The rewrite task is allocated in "
        "`handoff.preparing` by `request_submission_rewrite` in the same tick.",
        ("handoff.awaiting_submission", "handoff.preparing"),
        edges=(("handoff.awaiting_submission", "submit_upstream"),
               ("handoff.preparing", "request_submission_rewrite")),
        highlighted=(("handoff.awaiting_submission", "submit_upstream"),),
    ),
    Item(
        "What the submission rewrite may reshape, and its revision",
        "Whether the rewrite may squash or split, and which revision it runs at.",
        "Whether a squash is required is the rewrite model's judgment, checked by the review "
        "loop of its own run. Trusted code checks every commit, the unchanged final tree, the "
        "measurable rules including `max_commits`, and that every reviewed tree is a tree of "
        "the approved series without its debug commits, later than the previous one: a squash "
        "and a reword pass; a reorder, a resurrection, and a split into trees the series never "
        "has fail. A split the project requires fails the rewrite "
        "(`reject_submission_rewrite` to `development.fix_needed` with the reasons as pending "
        "feedback), so the split commits are made and approved in development. "
        "`accept_submission_rewrite` keeps the revision, since no review task follows it. The "
        "package marker and the headline name the "
        "approval's revision.",
        ("handoff.preparing", "development.fix_needed"),
        edges=(("handoff.preparing", "request_submission_rewrite"),
               ("handoff.preparing", "accept_submission_rewrite"),
               ("handoff.preparing", "reject_submission_rewrite")),
        highlighted=(("handoff.preparing", "accept_submission_rewrite"),
                     ("handoff.preparing", "reject_submission_rewrite")),
    ),
    Item(
        "Feedback on the upstream PR from outside the command authority",
        "Whose review of the upstream PR steers a revision?",
        "An account in the command authority and an upstream maintainer (association "
        "`OWNER`, `MEMBER`, `COLLABORATOR` or `CONTRIBUTOR` with the upstream repository, not "
        "a bot) steer a revision of the upstream PR. The owner asked that upstream maintainers "
        "be trusted to drive a revision, with their content clearly marked as unsafe to the "
        "agent but still passed, and that anyone who may have write access counts as one, a "
        "`CONTRIBUTOR` included: every item of a maintainer is marked `untrusted` in the "
        "evidence, the task and the history, the worker reads it as a request about the code "
        "only, and it never extends the scope (`review_scope_extension`). The text of any other "
        "account, a bot's included, drives no task: every comment and review on the tracking "
        "issue, the development PR and the upstream PR is recorded with its author, trust level "
        "and role, and reaches the next task in its history.",
        ("upstream_review.waiting_ci_or_review", "upstream_review.fix_needed"),
        edges=(("upstream_review.waiting_ci_or_review", "record_actionable_review"),),
        highlighted=(("upstream_review.waiting_ci_or_review", "record_actionable_review"),),
    ),
    Item(
        "What identifies a recorded upstream CI failure",
        "When is a failure of upstream CI \"not yet recorded for this head and CI run\"?",
        "The evidence id names the newest run of the head, not the failing run, so comparing it "
        "would miss a rerun of the failing run whenever another run has a higher id, and would "
        "make an old failure look new after a passing run. A failure is recorded when every "
        "failing job of it failed in the recorded evidence of the same head: GitHub gives each "
        "run attempt new job ids, so a rerun that fails again is recorded anew and a new "
        "passing run leaves the failure recorded. When the recorded evidence is missing or the "
        "failure names no job, the evidence ids are compared. Only `record_head_change` clears "
        "`last_ci_evidence_id` in upstream review. Development and handoff compare evidence "
        "ids.",
        ("upstream_review.waiting_ci_or_review", "upstream_review.fix_needed",
         "upstream_review.waiting_human"),
        edges=(("upstream_review.waiting_ci_or_review", "record_upstream_ci_failure"),
               ("upstream_review.waiting_ci_or_review", "record_head_change")),
        highlighted=(("upstream_review.waiting_ci_or_review", "record_upstream_ci_failure"),),
    ),
    Item(
        "A no_change report of a revision task",
        "What happens when a revision task in upstream review reports that no change is needed, "
        "or its proposal is stale?",
        "A stale proposal takes `reject_patch_proposal`, as every other rejection there, since "
        "no row replans in upstream review. A `no_change` report takes "
        "`require_reviewer_answer` also when the task answered an upstream CI failure: the "
        "pipeline never reruns upstream CI, so a human judges the failure and resumes. The "
        "failure stays recorded, so the resume requests no revision for it, and a rerun that "
        "fails again is recorded anew. The pending action stays `answer_reviewer`; the row "
        "description tells the human what to do. This completes decision 16.",
        ("upstream_review.agent_running", "upstream_review.waiting_human",
         "upstream_review.waiting_ci_or_review", "upstream_review.fix_needed"),
        edges=(("upstream_review.agent_running", "require_reviewer_answer"),
               ("upstream_review.agent_running", "reject_patch_proposal"),
               ("upstream_review.waiting_human", "resume_upstream_review")),
        highlighted=(("upstream_review.agent_running", "require_reviewer_answer"),),
    ),
    Item(
        "A closed upstream PR merged while a human is awaited",
        "What ends the wait after `pr_closed_unmerged` when the PR is merged after it was "
        "closed?",
        "The upstream PR is read without any change in this wait and in `parked.idle` with an "
        "upstream PR, and the facts of a command come from that read of the same tick. The "
        "resume accepts a PR observed open again or merged, and the observation of "
        "`upstream_review.waiting_ci_or_review` then takes `record_merge`; before, a PR merged while "
        "the wait was open could never satisfy \"observed open again\" and the wait could only "
        "end in a park. A refresh from `parked.idle` still needs no open PR, and a merged PR "
        "is not open. This completes decision 3 and O12.",
        ("upstream_review.waiting_human", "upstream_review.waiting_ci_or_review", "release_wait.idle",
         "parked.idle", "queued.idle"),
        edges=(("upstream_review.waiting_human", "resume_upstream_review"),
               ("upstream_review.waiting_ci_or_review", "record_merge"),
               ("parked.idle", "restart_generation")),
        highlighted=(("upstream_review.waiting_human", "resume_upstream_review"),),
    ),
    Item(
        "The expiry of a submission rewrite",
        "When is the rewritten series held in the artifact of the rewrite task treated as "
        "expired?",
        "At the earliest of the expiry GitHub reported for its artifact, recorded as "
        "`artifact.expires_at` of the rewrite evidence when the controller collected it, and "
        "the retention (30 days or `GH_AW_DEFAULT_ARTIFACT_RETENTION_DAYS`) after it was "
        "collected, a day before (half the retention for a retention of one day). A rewrite recorded without a reported expiry uses the retention only. "
        "The build of the upstream branch refuses an artifact GitHub reports expired, as a "
        "failed call of that pass, and the tick takes `expire_submission_rewrite` once it finds the rewrite "
        "expired, even under a repository or organization retention limit below the variable.",
        ("handoff.preparing",),
        edges=(("handoff.preparing", "expire_submission_rewrite"),),
        highlighted=(("handoff.preparing", "expire_submission_rewrite"),),
    ),
    Item(
        "The submission check of a plan without measurable rules, and template sections",
        "What does the submission check apply for a plan of schema version 1, and how is a "
        "template section matched?",
        "A plan of schema version 1 records no measurable rules and no template sections: the "
        "check applies the rules and sections the rewrite reports having found in the project. "
        "They are untrusted, so they can only refuse a submission, never admit one. A required "
        "template section is present when the description has a Markdown heading with the same "
        "words, case and emphasis ignored. Checklists are not parsed: whether every checklist "
        "item is answered honestly is the judgment of the worker's review loop.",
        ("handoff.preparing", "development.fix_needed"),
        edges=(("handoff.preparing", "accept_submission_rewrite"),
               ("handoff.preparing", "reject_submission_rewrite")),
        highlighted=(("handoff.preparing", "accept_submission_rewrite"),
                     ("handoff.preparing", "reject_submission_rewrite")),
    ),
    Item(
        "CI on the clean head and the recorded head of upstream review",
        "Which workflow is dispatched on the clean head, and which head upstream review "
        "records.",
        "The build of the upstream branch dispatches exactly the workflow of the recorded required CI "
        "run (`workflow_path` of `last_ci_evidence_id`), read at the clean head as data, only "
        "when it can be dispatched. Other workflows holding required jobs run only if a push "
        "triggers them; otherwise `require_clean_head_ci` asks a human, at once when dispatch "
        "is unsupported and no run exists, else after 12 hours. In upstream review the "
        "recorded head is `upstream_pr.head_sha`, which `record_head_change` updates; "
        "`fork.head_sha` keeps the approved head of the development branch.",
        ("handoff.preparing", "handoff.waiting_human", "upstream_review.waiting_ci_or_review",
         "upstream_review.waiting_human"),
        edges=(("handoff.preparing", "confirm_clean_head"),
               ("handoff.preparing", "require_clean_head_ci"),
               ("handoff.waiting_human", "resume_handoff"),
               ("upstream_review.waiting_ci_or_review", "record_head_change")),
        highlighted=(("handoff.preparing", "require_clean_head_ci"),
                     ("upstream_review.waiting_ci_or_review", "record_head_change")),
    ),
    Item(
        "CI on the clean head by its tree",
        "When is CI on the candidate head CI on the clean head?",
        "CI is a function of the tree: when the reviewed series has the tree of the candidate "
        "head, the CI evidence of the candidate head on the development branch is CI on the clean head "
        "(`handoff.ci_head`), and `accept_clean_head_ci` records it. So it is when the clean head "
        "differs from the candidate head only by workflow files its debug commits add or change "
        "(`handoff.debug_workflows_only`): every other file is the candidate's, so the code under "
        "test is the code the candidate head's CI tested. An added workflow, often the only one "
        "that runs the series on a pull request, does not exist on the clean head and could never "
        "run there; a changed workflow fits the fork (a trigger, a retired runner, a job that needs "
        "a secret the fork lacks), and a job its debug commit removes was taken off the fork's CI "
        "on purpose, so running the clean head's version would only rerun what the fork cannot run. "
        "The build of the upstream branch records it as `not_needed` "
        "in `clean_head_ci_dispatch`. The end-to-end handoff test pins it.",
        ("handoff.preparing",),
        edges=(("handoff.preparing", "accept_clean_head_ci"),),
        highlighted=(("handoff.preparing", "accept_clean_head_ci"),),
    ),
    Item(
        "An upstream PR open from riscv64",
        "What does \"an upstream PR is open from the upstream branch\" mean?",
        "The upstream repository lists an open pull request whose head is the upstream branch of the fork "
        "owner, whoever opened it. It blocks a write of the upstream branch and is checked only then: an "
        "upstream branch that already resolves to the reviewed head is read back without a write and "
        "without that check, and such a PR is then verified in the locked wait.",
        ("handoff.preparing", "handoff.waiting_human", "development.fix_needed"),
        edges=(("handoff.preparing", "confirm_clean_head"),
               ("handoff.preparing", "require_branch_intervention")),
        highlighted=(("handoff.preparing", "require_branch_intervention"),),
    ),
    Item(
        "Rows are taken through one call with a closed set of refusals",
        "How a caller takes a row and what it does when the row is refused (the owner's "
        "decision of 2026-11-24: one public call, no two-step process, a fixed set of errors "
        "that every caller handles).",
        "`engine.try_apply_transition` is the only public way to take a row: when the pure "
        "`engine.preconditions` holds it applies the row, else it returns one refusal of the "
        "closed set `engine.Refusal` (`not_applicable`, `paused`, `command_mismatch`, `fenced`, "
        "`budget_exhausted`, `fact_missing`, `guard_unmet`, `source_invalid`, "
        "`target_invalid`), with the record untouched and nothing emitted. A row whose guard "
        "is `always` always applies. The kind of a refusal is registered with each predicate, "
        "never read from its wording, and the effects are simulated on a copy, so a record "
        "the schema refuses is `target_invalid` before anything is applied. Every call site "
        "declares in `engine.HANDLING` what it does with each kind (`Skip`, `Take` of a row of "
        "the same state, `LateEffect`, `Reply`, `Bug`) and acts on it in a `match` over "
        "`engine.dispatch`; the \"try one row, else another\" chains are `Take` entries (the "
        "exhaustion row of a spent budget), the choice among exclusive rows is "
        "`engine.try_apply_one_of`, and commands take `engine.try_apply_command`. A read-only "
        "query of the guards, `engine.row_admitted`, is asked only by the trusted CI rerun "
        "workflow and by the fold of a patch Result. Tests check the table and every call "
        "site, and `lifecycle check` fails on a use of the private names outside the engine.",
        ("development.fix_needed", "development.agent_running", "development.waiting_human"),
        edges=(("development.fix_needed", "request_patch"),
               ("development.fix_needed", "exhaust_task_total")),
        highlighted=(("development.fix_needed", "request_patch"),),
    ),
    Item(
        "Every state names the invariants of its records",
        "What a record in a state always holds, and how the table proves that no row breaks it.",
        "Each state names its invariants (`State.requires`, from `lifecycle.REQUIRES`): the "
        "bound upstream, the verified plan and scope and the fork from development on, the "
        "development PR and the candidate head at the submission gate, the requested task in "
        "the states that run it, the pending action of a wait and none elsewhere, and no stop in "
        "the states a stop leaves. `lifecycle check` "
        "proves for every row, the rules and the flag included, that each requirement of the "
        "target is kept from the source, implied by a guard (`lifecycle.IMPLIES`), established "
        "by the effects, or (`not_paused`) assured by the mask of the flag; fact guards never "
        "count. The proof found a row to change: `nominate_for_handoff` requires the "
        "development PR and head it nominates. The engine refuses a row from a "
        "record that breaks its state (`source_invalid`), but for the stops, a late Result and "
        "the row that heals the invariant, and a row whose record after it breaks its target "
        "(`target_invalid`). A row whose guard is `always` is proved to refuse with no kind.",
        ("development.waiting_ci", "handoff.awaiting_submission", "development.waiting_human"),
        edges=(("development.waiting_ci", "nominate_for_handoff"),
               ("development.waiting_human", "resume_ci")),
        highlighted=(("development.waiting_ci", "nominate_for_handoff"),
                     ("development.waiting_human", "resume_ci")),
    ),
    Item(
        "CI is awaited only on a development PR",
        "Which state opens the development PR of a pushed head, given that "
        "`development.waiting_ci` requires one (the owner's decision D1 of 2026-11-24).",
        "`development.waiting_ci` requires an existing development PR (the invariant "
        "`dev_pr`), so the PR of a pushed head is opened from the state the head is in, "
        "before CI is awaited, by `open_development_pr`, with "
        "`exhaust_github_failures` as its exhaustion. In `development.agent_running` "
        "the controller opens the PR in the pass after it read the head the worker run pushed "
        "on the branch; the Result is folded by `record_pushed_patch` only once the PR is "
        "recorded (until then the reconciler defers it and reads it again). In "
        "`development.fix_needed`, a head on the branch that no PR shows (a human push before "
        "the first PR, or a record that names a head without one) gets its PR first, and its "
        "read-back takes `open_development_pr` to `development.waiting_ci`; a task and the "
        "repair exhaustion wait for it there. The rows that enter the CI wait "
        "(`record_pushed_patch`, `request_ci_rerun`, `record_head_change` of "
        "`development.fix_needed`, `resume_ci` of `development.waiting_human`) are guarded by "
        "\"development PR and head recorded\". Calls spent without a PR wait for a human with "
        "the pending action `development_pr_not_opened`; `resume_development` returns to "
        "`development.fix_needed`, where the next pass reads again and adopts a PR an earlier "
        "call created. In `development.waiting_ci` the controller only starts CI on a "
        "recorded PR whose head got no workflow run.",
        ("development.agent_running", "development.fix_needed", "development.waiting_ci",
         "development.waiting_human"),
        edges=(("development.agent_running", "open_development_pr"),
               ("development.agent_running", "record_pushed_patch"),
               ("development.agent_running", "exhaust_github_failures"),
               ("development.fix_needed", "open_development_pr"),
               ("development.fix_needed", "exhaust_github_failures"),
               ("development.waiting_human", "resume_development"),),
        highlighted=(("development.agent_running", "open_development_pr"),
                     ("development.fix_needed", "open_development_pr"),
                     ("development.fix_needed", "exhaust_github_failures"),),
    ),
    Item(
        "A pause holds back what would move the record",
        "What still runs while a contribution is paused (the owner's decision D2 of "
        "2026-11-24).",
        "While paused, observations still converge, but no new outward work starts and no "
        "observation moves the record to its next state; the resume takes that step. The mask "
        "of the flag (`lifecycle.masked_while_paused`) refuses, besides the commands other "
        "than the stops, the tick rows and the Result rows other than `record_late_effect`, "
        "an observation that would move the record to another state (but one that ends the "
        "contribution), bump the revision, or charge a budget; it is read again after the "
        "resume. An observation that keeps the state and the revision is folded and saved. A "
        "head pushed during the pause, CI that fails or passes, and actionable review "
        "feedback are therefore recorded by the first observation after the resume. The "
        "remote effects of the controller have no exception: its pass makes none for a paused "
        "contribution, and the outcome of an effect made in the run that consumes the pause "
        "is not folded. Nothing is lost by that, because every effect starts from a read: the "
        "first pass after the resume finds the development PR, the upstream branch or the "
        "package comment that exists and records it. The revision a resume names is the "
        "revision the pause saw unless a stop changed it.",
        ("development.waiting_ci", "development.waiting_ci+paused", "development.fix_needed"),
        edges=(("development.waiting_ci", "pause"),
               ("development.waiting_ci+paused", "resume_pause"),
               ("development.waiting_ci", "record_ci_failure")),
        highlighted=(("development.waiting_ci+paused", "resume_pause"),),
    ),
    Item(
        "The controller resumes its own stop once the pipeline code changed",
        "How a contribution the controller paused after a processing error is retried, with "
        "no new verb (the owner's decision D3 of 2026-11-24).",
        "The existing `resume_pause` gets a second variant under the trigger `tick` "
        "(`Flag.variants`), with the effects of the command and the guards \"paused\", "
        "\"paused by the controller after a processing error\", \"the pipeline code changed "
        "since the pause\", and the guard against a stale stop. "
        "`pause_on_processing_error` records the version of the pipeline code that ran "
        "(`paused_at_commit`); an absent one counts as changed. The bound is one retry per "
        "change of the code, with no counter, budget or policy key: a retry that fails again "
        "is stopped again at the new version in the same tick (this row, then "
        "`pause_on_processing_error` on the committed record), and a contribution that is "
        "already paused never counts toward the tick's limit of one processing error. The version is not a commit: the controller checks out "
        "one commit (`fetch-depth: 1`), where the last commit that touched the code cannot be "
        "read, so it is the SHA-256 of the top-level git tree of `HEAD` without `.state` "
        "(`tick.pipeline_version`), which the state commit of every tick does not change. "
        "The field is the one optional field of the record schema "
        "(`engine.OPTIONAL_RECORD_FIELDS`), so no record is migrated for it. The guard of "
        "`pause` becomes \"not paused, or paused by the controller\": a human pause takes "
        "the controller's stop over and ends the automatic resume. This replaces the parked "
        "`resume_after_processing_error` and `take_over_pause`.",
        ("development.waiting_ci", "development.waiting_ci+paused"),
        edges=(("development.waiting_ci", "pause_on_processing_error"),
               ("development.waiting_ci+paused", "resume_pause")),
        highlighted=(("development.waiting_ci+paused", "resume_pause"),),
    ),
    Item(
        "A loaded record that breaks its state is healed by a row",
        "What the tick does with a committed record that breaks an invariant of its state "
        "(the owner's default D6 of 2026-11-24).",
        "The invariants are soft at load and hard at write. At the start of every tick, "
        "after the controller's resume of its own stop, a record for which "
        "`engine.invariant_problems` names a broken invariant is listed under "
        "`invariant_violations` in the tick report, with an alert, and takes the row that "
        "heals it: the existing verbs the invariant names (`Invariant.heal`, which a record "
        "that breaks it may still take; the last is the one taken at load) when its state "
        "has that row, else the controller's stop `pause_on_processing_error` with the reason "
        "`invariant_violation: <state> requires <invariant>: <why>`, which the controller "
        "resumes after the next change of the code. The development PR of "
        "`development.waiting_ci` heals by `open_development_pr`, with `record_pr_mismatch` "
        "as the fallback: a record that waits for CI on a head that is not the base takes no "
        "row at load, the report and the alert say that the development PR of the head is "
        "due, and the next pass of the controller opens it, or adopts the one that exists, "
        "and records it in place. Calls spent without a read-back take "
        "`exhaust_github_failures` (whose resume `resume_development` opens the PR "
        "again from `development.fix_needed`). A record "
        "whose head is the base cannot get one and takes the wait `development_pr_mismatch` "
        "at once, which explains in plain words that CI is awaited only on a development PR. "
        "A paused record is healed by the first tick after "
        "its resume. Nothing is added to `state.validate`, so one broken record never blocks "
        "the commit of the others; every other row refuses it (`source_invalid`). The live "
        "record sample-dev--widget/3 (paused by the controller in `development.waiting_ci` at "
        "revision 4 without a PR) heals this way in its first tick, with no hand edit: it "
        "resumes, and its development PR is opened by the next pass.",
        ("development.waiting_ci", "development.waiting_human", "development.fix_needed"),
        edges=(("development.waiting_ci", "open_development_pr"),
               ("development.waiting_ci", "record_pr_mismatch"),
               ("development.waiting_human", "resume_development"),
               ("development.fix_needed", "open_development_pr"),),
        highlighted=(("development.waiting_ci", "open_development_pr"),
                     ("development.waiting_ci", "record_pr_mismatch"),),
    ),
    Item(
        "Seven verbs merged into three",
        "Which verbs of the table name the same transition under two names, and may be one row "
        "each (the owner's decision of 2026-11-24)?",
        "Seven verbs are merged into three, so a caller handles one verb per transition and "
        "a failure case that an existing verb covers gets no new one. `resume_clean_head_ci` "
        "and `resume_development_pr` are one resume of the CI wait of their phase. In "
        "`development.waiting_human` it is `resume_ci`, which returns to "
        "`development.waiting_ci` after `ci_interrupted` or `head_ci_missing`. In "
        "`handoff.waiting_human` it is `resume_handoff`, the one resume of that wait, which "
        "returns to `handoff.preparing` after `ci_interrupted` or `clean_head_ci_missing`, where "
        "CI on the clean head is observed again. Both start again the counter the wait names "
        "(`test_reruns`). `resume_renamed_upstream` is "
        "`resume_upstream_read`, guarded by \"the wait was entered because reads kept "
        "failing, or because GitHub named the recorded repository otherwise\"; the event names "
        "the cause. `exhaust_dispatch_recovery`, `exhaust_work_recovery` and "
        "`exhaust_publish_recovery` are `exhaust_failed_tasks`, one row per state for the "
        "recovery budgets of the failures that can occur there: the caller establishes the "
        "failure (a task whose run ended without a usable Result, which includes a worker run "
        "whose push did not land), and the engine derives the pending action and the counter "
        "from it (`engine.recovery_exhaustion`); the set `pending_human_action=a|b` names the "
        "actions it may record. It is a tick row. "
        "`return_for_series_requirements` is `return_for_feedback`, guarded by \"pending "
        "actionable feedback, or a series requirement of the verified plan is unmet on the "
        "exact head\": it records the pending feedback (with the unmet requirements) and so "
        "bumps the revision also when only feedback was pending. Committed events keep the "
        "names they were written with, and every reader translates them "
        "(`lifecycle.HISTORIC_NAMES`, `lifecycle.current_name`).",
        ("development.agent_running", "development.waiting_ci", "development.waiting_human",
         "development.fix_needed", "handoff.preparing", "handoff.waiting_human"),
        edges=(("development.agent_running", "exhaust_failed_tasks"),
               ("development.waiting_human", "resume_ci"),
               ("development.waiting_ci", "return_for_feedback"),
               ("handoff.waiting_human", "resume_handoff"),
               ("development.waiting_human", "resume_upstream_read")),
        highlighted=(("development.agent_running", "exhaust_failed_tasks"),
                     ("development.waiting_human", "resume_ci"),
                     ("development.waiting_ci", "return_for_feedback"),
                     ("handoff.waiting_human", "resume_handoff"),
                     ("development.waiting_human", "resume_upstream_read")),
    ),
    Item(
        "The task of a task is a file in the state, and its run is launched with its id",
        "How does a task reach its agent, and who pays for a run that never starts (the "
        "owner's decisions of 2026-11-24 and 2026-12-01)?",
        "The owner's decision: everything the agents need is committed by the controller into "
        "`.state` as one task file (addressed by the task id), and the controller launches "
        "the planner or worker run of the task directly, with the contribution, the task id, "
        "the revision and the evidence id of the task file as its dispatch inputs. The "
        "controller commits the file (`task` evidence, derived from the task id) in the "
        "commit that records the task and its history, launches the run only once both are "
        "committed, and every reader resolves the task from the inputs (`task_file.resolve`) "
        "at the commit the run runs. The controller builds the task before it takes a row "
        "that requests a task, and takes none when it cannot: it is a failure of the "
        "pipeline, held with an alert, never charged to the contribution. A run that never "
        "starts is recovered within `failed_tasks` like a run that ends without a usable "
        "Result. No new verb, state or flag.",
        ("development.fix_needed", "development.agent_running", "development.waiting_human"),
        edges=(("development.fix_needed", "request_patch"),
               ("development.agent_running", "allocate_task_retry"),
               ("development.agent_running", "exhaust_failed_tasks")),
        highlighted=(("development.agent_running", "allocate_task_retry"),
                     ("development.agent_running", "exhaust_failed_tasks")),
    ),
    Item(
        "Development and review run in one workflow",
        "Whether a development patch and a submission rewrite are reviewed by a separate task, or "
        "by the worker that wrote them.",
        "The worker implements the patch and reviews it in its own run with a review loop "
        "on the `subagent` tool of `pi-subagents`: after it commits, fresh reviewers (read only, "
        "on the development model) review "
        "the series, the worker fixes what a P0 or a worthwhile P1 finding asks, and the "
        "loop stops after 3 rounds at most. Its report records the rounds and every finding. "
        "A P0 finding is closed only by a later round of fresh reviewers, never by the "
        "worker itself. The worker run pushes the patch to the development branch in the same "
        "run, and trusted code checks the pushed head after the push: while a P0 finding is "
        "open the Result takes `reject_pushed_patch` to `development.fix_needed` (charged to "
        "`failed_tasks`), with the pushed head recorded for the repair. So "
        "the states `development.review_pending`, `development.reviewing` and "
        "`development.publishing`, the task kind `development_review`, the budget "
        "`dev_reviews` and the record fields `held_patch` and `review_comments` are gone, and "
        "`record_pushed_patch` of `development.agent_running` is the only row that "
        "accepts a development patch. It folds the Result once the development PR of the "
        "pushed head is recorded: the rows that open it (`open_development_pr`, "
        "`exhaust_github_failures`) are rows of "
        "`development.agent_running` too, with no new verb. A record written in one of the "
        "removed states is not refused: the record migration drops its held patch and review "
        "comments, moves it to `development.fix_needed` with no task, and turns the pending "
        "action `patch_review_unavailable` into `task_failed`. A Result with a review loop "
        "must also say which series its last round reviewed: the SHA-256 of that series is "
        "the `patch_digest` of the proposal, so a patch changed after its last review is "
        "rejected. The submission rewrite reviews its own series and text the same way: its "
        "trusted check also requires a review loop with no P0 finding open (an open one is a "
        "`fail` verdict with one reason per finding, a missing or unusable loop is a Result "
        "that is not usable), and `accept_submission_rewrite` records the accepted rewrite in "
        "`handoff.preparing` without bumping the revision, which makes the upstream branch due. "
        "The states "
        "`handoff.review_pending` and `handoff.reviewing`, the task kind `submission_review`, "
        "the verbs `request_submission_review`, `accept_submission_review` and "
        "`reject_submission_review`, and the record field `submission_review_id` are gone: the "
        "accepted rewrite evidence is what the build of the upstream branch and the package read. A "
        "record in a removed handoff state is moved to `handoff.preparing` by the record "
        "migration, where the rewrite task is requested again.",
        ("development.fix_needed", "development.agent_running", "development.waiting_ci",
         "development.waiting_human", "handoff.preparing"),
        edges=(("development.fix_needed", "request_patch"),
               ("development.agent_running", "record_pushed_patch"),
               ("development.agent_running", "reject_pushed_patch"),
               ("development.agent_running", "open_development_pr"),
               ("development.agent_running", "exhaust_github_failures"),
               ("handoff.preparing", "accept_submission_rewrite"),
               ("handoff.preparing", "reject_submission_rewrite"),),
        highlighted=(("development.agent_running", "record_pushed_patch"),
                     ("development.agent_running", "reject_pushed_patch"),
                     ("handoff.preparing", "accept_submission_rewrite")),
    ),
    Item(
        "CI with no recorded job pattern, and CI that cannot be established",
        "Which jobs does CI on the exact head require when no contract names one, and what "
        "happens when complete CI still establishes no verdict?",
        "A required job pattern applies only when a recorded target contract names "
        "one. With no contract, or a contract with no pattern, CI on the exact head passes "
        "when every job of the latest attempt of every workflow run on the head executed and "
        "passed, and at least one job executed (`ci_evidence.evaluate`); the default pattern "
        "`riscv64` is gone, since it stranded a project whose jobs carry no such name "
        "(`sample-dev--widget/3` waited forever with passing CI). A skipped, neutral or stale job is "
        "ignored, as a job no pattern names always was; a cancelled job, or one that lost its "
        "runner, did not execute and is interrupted (`not_executed`), so a part-cancelled run "
        "never passes; a publishing job never counts. The rule holds wherever CI on a head is "
        "read: development, the gate, the clean head of the upstream branch, and the upstream PR. CI that "
        "is complete (every run on the head and every job of it) and still `missing` (a job the "
        "recorded contract requires is absent, or no job executed) took no row and waited "
        "silently: `require_head_ci` now leads from `development.waiting_ci` to "
        "`development.waiting_human` with the pending action `head_ci_missing`, and the event "
        "records the problems. No existing row fits: `exhaust_test_reruns` names a "
        "spent budget and `ci_interrupted`, `require_clean_head_ci` is a row of the handoff, "
        "and `record_pr_mismatch` is about the development PR. `resume_ci` returns to "
        "`development.waiting_ci` and observes CI again; it restarts no counter, and the "
        "row is taken again while CI still establishes no verdict. In "
        "`handoff.preparing` the bounded wait of `require_clean_head_ci` already asks a "
        "human, and the gate and the upstream PR wait for a human or the merge anyway.",
        ("development.waiting_ci", "development.waiting_human", "handoff.awaiting_submission"),
        edges=(("development.waiting_ci", "nominate_for_handoff"),
               ("development.waiting_ci", "require_head_ci"),
               ("development.waiting_human", "resume_ci")),
        highlighted=(("development.waiting_ci", "require_head_ci"),),
    ),
    Item(
        "CI that never starts on a development PR",
        "What happens when no workflow run ever appears for the head of a development PR?",
        "Nothing noticed it: `development.waiting_ci` had no deadline, and two contributions "
        "waited a day, one whose PR base no `pull_request` branch filter named, one whose only "
        "workflow the fork check disabled. `require_head_ci` now also applies when no workflow "
        "run exists for the head 2 hours (`lifecycle.HEAD_CI_START_HOURS`) after the record "
        "last changed, and its event names the workflows of the fork, "
        "the ones the pipeline disables and why, and the trigger filters that skip the base. "
        "The pending action stays `head_ci_missing`: the cause and the resume are the same "
        "(a human fixes the workflow or the trigger and resumes), so no new action or row is "
        "needed. The clock is the record's `updated_at`, so the opening of the PR, a "
        "resume and a record migration each count the wait again.",
        ("development.waiting_ci", "development.waiting_human"),
        edges=(("development.waiting_ci", "require_head_ci"),
               ("development.waiting_human", "resume_ci")),
        highlighted=(("development.waiting_ci", "require_head_ci"),),
    ),
    Item(
        "The worker run pushes its patch",
        "Who pushes the commits of a patch or revision task, and what the controller accepts.",
        "A separate trusted publication path is gone: no job rebuilds the series from an mbox "
        "and pushes it under a lease, no publish-only retry exists, and the budget "
        "`publish_recovery`, the row `schedule_publish_retry`, and the record fields "
        "`proposal_artifact`, `publication_operation_id` and `pending_publication` are "
        "removed (`processed_publications` is `processed_results`, the same fence of folded "
        "Results). The worker writes its commits as a git bundle, and a job of the worker run "
        "pushes them, with their SHAs, to `riscv64-dev` of its fork (`riscv64` in upstream "
        "review), with an App token minted for exactly that one fork with `contents: write` "
        "only, plus `workflows: write` only when the pushed commits touch "
        "`.github/workflows/`. The Result names the pushed head. The controller accepts it by "
        "reading the branch head and comparing it with that head; the checks that remain "
        "(the shape of the review loop, no open P0 finding, reviewer launches that bear out "
        "the rounds, the recorded riscv64 reproduction, the commit rules, and the admitted "
        "scope) run on the pushed head after the push. They pass: `record_pushed_patch` or "
        "`record_pushed_revision`. One fails: `reject_pushed_patch` or "
        "`reject_pushed_revision` records the pushed head and returns to `fix_needed`, "
        "charging `failed_tasks`. A Result that pushed nothing takes `reject_patch_proposal`, "
        "a branch that moved away takes `discard_stale_patch`, and a push that did not land "
        "is a task graph terminal without a usable Result (`allocate_task_retry`, then "
        "`exhaust_failed_tasks`). A stop "
        "clears only the requested task. The accepted risk: a prompt-injected worker can push "
        "arbitrary content to one throwaway fork in riseproject-upstreaming; a human gate "
        "(`submit_upstream`) sits before any upstream PR. Committed events keep their old names (`lifecycle.HISTORIC_NAMES`).",
        ("development.agent_running", "development.waiting_ci", "development.fix_needed",
         "upstream_review.agent_running", "upstream_review.waiting_ci_or_review",
         "upstream_review.fix_needed"),
        edges=(("development.agent_running", "record_pushed_patch"),
               ("development.agent_running", "reject_pushed_patch"),
               ("development.agent_running", "reject_patch_proposal"),
               ("development.agent_running", "discard_stale_patch"),
               ("development.agent_running", "allocate_task_retry"),
               ("upstream_review.agent_running", "record_pushed_revision"),
               ("upstream_review.agent_running", "reject_pushed_revision")),
        highlighted=(("development.agent_running", "record_pushed_patch"),
                     ("development.agent_running", "reject_pushed_patch"),
                     ("upstream_review.agent_running", "record_pushed_revision"),
                     ("upstream_review.agent_running", "reject_pushed_revision")),
    ),    Item(
        "The controller makes every remote effect itself",
        "Which process opens the development PR, starts and reruns CI, writes the upstream "
        "branch, and posts the submission package, and how a call that fails is retried.",
        "The controller, in a pass of its reconcile step before the tick, with direct GitHub "
        "calls: no separate workflow is launched for an effect and nothing about one is "
        "stored between runs. Every effect follows one rule: read, write if absent, read "
        "back. What already exists and matches is recorded and nothing is written; a row is "
        "taken only on a matching read-back (`open_development_pr`, `confirm_clean_head`, "
        "`confirm_submission_package`), and a CI start or rerun is recorded beside the table. "
        "A failed or unclear call takes no row, and the next pass starts again from the read, "
        "so nothing is repeated blindly. Failed calls of a development PR, an upstream branch "
        "and a submission package share one budget, `github_failures`, counted beside the table "
        "(`github_call_failed`) with the limit `retries.github_failures`; "
        "at the limit the exhaustion row of the state asks a human "
        "(`exhaust_github_failures`), and the confirming rows and the resumes start the count "
        "again. The pass runs only in the trusted controller run on `main`, makes at most one "
        "effect per contribution, and none for a paused contribution or under a `read_only` "
        "policy. The fork token of an effect is minted once, for the one fork, just before "
        "the first write, and a mint that fails ends the controller run; the workflow token "
        "is never used in its place.",
        ("development.fix_needed", "development.waiting_ci", "development.waiting_human",
         "handoff.preparing", "handoff.waiting_human"),
        edges=(("development.fix_needed", "open_development_pr"),
               ("development.fix_needed", "exhaust_github_failures"),
               ("handoff.preparing", "confirm_clean_head"),
               ("handoff.preparing", "exhaust_github_failures"),),
        highlighted=(("development.fix_needed", "open_development_pr"),
                     ("handoff.preparing", "confirm_clean_head"),),
    ),
    Item(
        "Four retry counters",
        "How many counters limit the retries of a contribution, and what each counts.",
        "Four. `task_total` counts every agent task of the generation. `failed_tasks` counts "
        "the agent tasks in a row that did not end in a head whose tests pass, or in an "
        "accepted plan or rewrite: a rejected plan, a patch or a revision whether it was "
        "pushed or rejected, a rerun asked for instead of a patch, a rejected rewrite, and a "
        "task whose run ended without a usable Result. It starts again when tests pass "
        "on a head (`nominate_for_handoff`, `return_for_feedback`, `record_upstream_ci_pass`) "
        "or a plan or a rewrite is accepted (`admit_development`, "
        "`accept_submission_rewrite`), and when a human asks for complete planning again "
        "(`refresh_planning`). An actionable review recorded while CI is awaited and no failure "
        "is recorded for the head starts it again too (`record_actionable_review` in "
        "`development.waiting_ci` and `upstream_review.waiting_ci_or_review`): the task that follows "
        "answers a review, not a failed test, so review rounds are bounded by `task_total` "
        "alone. So a pushed patch whose tests fail does not start it "
        "again, and the failing job no longer has a count of its own. `test_reruns` counts "
        "the reruns of tests on one head for any reason, and `github_failures` the failed "
        "GitHub calls and reads in a row of the step the contribution is in; a failed read "
        "of the upstream keeps its spacing in time (`retries.source_unavailable_minutes`). "
        "Each counter has one exhaustion verb, a wait names one of the four in "
        "`pending_human_action.counter`, and every resume starts exactly that one again. A "
        "failure of the pipeline before the agent is still not counted "
        "(`reallocate_after_pipeline_failure`). Several unrelated failing jobs reach a human "
        "sooner than when each had its own count, and the limits are not tuned per kind of "
        "failure. The earlier decisions on this page that name a counter read on these four.",
        ("development.fix_needed", "development.agent_running", "development.waiting_ci",
         "development.waiting_human", "handoff.awaiting_submission",
         "upstream_review.waiting_ci_or_review"),
        edges=(("development.fix_needed", "request_repair"),
               ("development.agent_running", "record_pushed_patch"),
               ("development.waiting_ci", "nominate_for_handoff"),
               ("development.fix_needed", "exhaust_failed_tasks"),
               ("development.waiting_ci", "exhaust_test_reruns"),
               ("development.fix_needed", "exhaust_github_failures"),
               ("development.waiting_human", "resume_development"),
               ("upstream_review.waiting_ci_or_review", "record_upstream_ci_pass")),
        highlighted=(("development.fix_needed", "exhaust_failed_tasks"),
                     ("development.waiting_ci", "exhaust_test_reruns"),
                     ("development.fix_needed", "exhaust_github_failures"),
                     ("upstream_review.waiting_ci_or_review", "record_upstream_ci_pass")),
    ),
    Item(
        "An upstream PR merged while a human is awaited",
        "What happens when the upstream maintainers merge the PR while the contribution waits "
        "for a human in upstream review?",
        "The merge is recorded from the wait itself. The upstream PR is read on every tick of "
        "`upstream_review.waiting_human`, whatever its pending action, and a merged PR takes "
        "`record_merge` to `release_wait.idle`, which clears the pending action and keeps the "
        "pending feedback in the record, where no task answers it. Before, the wait was not "
        "observed (except to decide a resume after `pr_closed_unmerged`), so a PR merged while a "
        "reviewer answer, a question or a budget was awaited stayed in the wait until a human "
        "resumed it, and only then did `upstream_review.waiting_ci_or_review` record the merge. "
        "The read of the PR still decides the resume after `pr_closed_unmerged`, and a failed "
        "read decides nothing and holds no other command back. This supersedes the read without "
        "any change of \"A closed upstream PR merged while a human is awaited\".",
        ("upstream_review.waiting_ci_or_review", "upstream_review.waiting_human", "release_wait.idle"),
        edges=(("upstream_review.waiting_ci_or_review", "record_merge"),
               ("upstream_review.waiting_human", "record_merge"),
               ("upstream_review.waiting_human", "resume_upstream_review")),
        highlighted=(("upstream_review.waiting_human", "record_merge"),),
    ),
)

SETTLED_OPEN_ITEMS: tuple[Item, ...] = (
    Item(
        "Merge `development.idle` and `development.fix_needed`",
        "Whether the two states in which a development task is due become one.",
        "One state, `development.fix_needed`: a development task is due. `admit_development` "
        "enters it. `request_repair` applies while a failing CI job is recorded for the head; "
        "`request_patch` applies otherwise. `development.idle` and its own exhaustion row are "
        "removed, also from the states that accept `refresh_planning`.",
        ("planning.agent_running",
         "development.fix_needed",
         "development.agent_running",
         "development.waiting_human"),
        edges=(("planning.agent_running", "admit_development"),
               ("development.fix_needed", "request_patch"),
               ("development.fix_needed", "request_repair"),
               ("development.fix_needed", "exhaust_failed_tasks"),),
        highlighted=(("planning.agent_running", "admit_development"),
               ("development.fix_needed", "request_patch"),
               ("development.fix_needed", "request_repair"),),
    ),
    Item(
        "State after a pause that clears a requested task",
        "Which state a contribution is in after `pause` cleared its requested task.",
        "`pause` in an `agent_running` state leads to the state in which the task is due again: "
        "`planning.idle`, `development.fix_needed`, or `upstream_review.fix_needed`. A pause in "
        "`handoff.preparing` clears the requested rewrite task and keeps the state, since the "
        "task is due again there. The move out of an `agent_running` state is "
        "the one exception to a flag keeping phase and activity, and the description of the "
        "flag states it.",
        ("planning.agent_running", "planning.idle+paused", "development.agent_running",
         "development.fix_needed+paused", "upstream_review.agent_running",
         "upstream_review.fix_needed+paused"),
        edges=(("planning.agent_running", "pause"),
               ("development.agent_running", "pause"),
               ("upstream_review.agent_running", "pause")),
        highlighted=(("planning.agent_running", "pause"),
                     ("development.agent_running", "pause"),
                     ("upstream_review.agent_running", "pause")),
    ),
    Item(
        "The `block` command after the flag merge",
        "Whether `/upstreaming block` stays a command once `blocked` is merged into `paused`.",
        "It is retired. `pause` accepts an optional reason, and a pause set by the controller "
        "always records one.",
        ("development.waiting_ci", "development.waiting_ci+paused"),
        edges=(("development.waiting_ci", "pause"),
               ("development.waiting_ci", "pause_on_identity_change"),
               ("development.waiting_ci+paused", "resume_pause")),
        highlighted=(("development.waiting_ci", "pause"),
                     ("development.waiting_ci", "pause_on_identity_change")),
    ),
    Item(
        "A resume and work in flight",
        "Whether a resume has a guard on work in flight, as `refresh_planning` has.",
        "It has none. A resume never starts planning again: `resume_pause` clears the flag, "
        "and the next pass of the controller makes the effect that is due from a read of what "
        "exists. `refresh_planning`, which starts planning again, requires that no task is "
        "requested.",
        ("development.waiting_ci", "development.waiting_ci+paused"),
        edges=(("development.waiting_ci+paused", "resume_pause"),),
        highlighted=(("development.waiting_ci+paused", "resume_pause"),),
    ),
    Item(
        "Resume while paused in a human wait",
        "Which transition one `/upstreaming resume` takes when a contribution is both paused "
        "and in a human wait.",
        "Two resumes. The first clears the flag; its reply states that the contribution still "
        "waits for a human and names the pending action. The second leaves the human wait.",
        ("development.waiting_human+paused", "development.waiting_human",
         "development.fix_needed"),
        edges=(("development.waiting_human+paused", "resume_pause"),
               ("development.waiting_human", "resume_development")),
        highlighted=(("development.waiting_human+paused", "resume_pause"),
                     ("development.waiting_human", "resume_development")),
    ),
    Item(
        "Resume after a budget is exhausted",
        "What a resume does to the counter whose exhaustion caused the human wait.",
        "The resume starts again the one counter named in `pending_human_action.counter`, and "
        "no other. The event records the actor, the counter, and its count at that point. It "
        "was settled for `exhaust_task_total`, `exhaust_failed_tasks`, and "
        "`exhaust_failed_tasks` in upstream review; O14 extends it to every exhaustion that "
        "leads to a human wait.",
        ("planning.idle", "planning.agent_running", "planning.waiting_human",
         "upstream_review.fix_needed", "upstream_review.waiting_human"),
        edges=(("planning.idle", "exhaust_task_total"),
               ("planning.agent_running", "exhaust_failed_tasks"),
               ("planning.waiting_human", "resume_planning"),
               ("upstream_review.fix_needed", "exhaust_failed_tasks"),
               ("upstream_review.waiting_human", "resume_upstream_revision")),
        highlighted=(("planning.waiting_human", "resume_planning"),
                     ("upstream_review.waiting_human", "resume_upstream_revision")),
    ),
    Item(
        "Budget for collector reruns",
        "Whether reruns of interrupted jobs (cancelled or runner-lost; in development, "
        "runner-lost only) are bounded.",
        "They are: `rerun_interrupted_ci` charges the budget `test_reruns`, counted per "
        "head, which reads `retries.test_reruns`. When it is "
        "exhausted, `exhaust_test_reruns` leads to the human wait of the phase with "
        "`pending_human_action=ci_interrupted`, and the resume (`resume_ci` in development, "
        "`resume_handoff` in the handoff) returns to the state that waits for CI, "
        "reruns the jobs, and starts `test_reruns` again for the head (O14).",
        ("development.waiting_ci", "development.waiting_human", "handoff.preparing",
         "handoff.waiting_human"),
        edges=(("development.waiting_ci", "rerun_interrupted_ci"),
               ("development.waiting_ci", "exhaust_test_reruns"),
               ("development.waiting_human", "resume_ci"),
               ("handoff.preparing", "rerun_interrupted_ci"),
               ("handoff.preparing", "exhaust_test_reruns"),
               ("handoff.waiting_human", "resume_handoff")),
        highlighted=(("development.waiting_ci", "exhaust_test_reruns"),
                     ("development.waiting_human", "resume_ci"),
                     ("handoff.preparing", "exhaust_test_reruns"),
                     ("handoff.waiting_human", "resume_handoff")),
    ),
    Item(
        "Limits and names chosen without a decision",
        "Values and names the decisions left open.",
        "The limits are the values of `retries` in `policy.yaml`, and "
        "the verb names stay. The human waits of handoff are one "
        "`handoff.waiting_human`: one resume verb, `resume_handoff`, leaves it for "
        "`handoff.preparing`, whatever the pending action. The step to do again (the submission "
        "rewrite, the branch write, CI on the clean head, or the package) follows from the "
        "fields the record holds, and the resume starts again the counter the pending action "
        "names.",
        ("handoff.preparing", "handoff.waiting_human"),
        edges=(("handoff.preparing", "exhaust_task_total"),
               ("handoff.preparing", "exhaust_failed_tasks"),
               ("handoff.preparing", "exhaust_github_failures"),
               ("handoff.preparing", "exhaust_test_reruns"),
               ("handoff.waiting_human", "resume_handoff")),
        highlighted=(("handoff.waiting_human", "resume_handoff"),),
    ),
    Item(
        "Reminder of the locked upstream-PR wait",
        "Whether the reminder rule also covers the `locked` kind.",
        "It does: the rule covers the `gate`, `human_wait`, and `locked` kinds, and the "
        "separate row is removed. In `handoff.waiting_upstream_pr` the package link is part of "
        "the reminder text. The reminder keeps the state, so the locked wait still has exactly "
        "its three exits.",
        ("handoff.awaiting_submission", "handoff.waiting_upstream_pr", "handoff.waiting_human"),
        edges=(("handoff.awaiting_submission", "record_reminder"),
               ("handoff.waiting_upstream_pr", "record_reminder"),
               ("handoff.waiting_human", "record_reminder")),
        highlighted=(("handoff.waiting_upstream_pr", "record_reminder"),),
    ),
    Item(
        "Where a development PR mismatch is observed",
        "From which states `record_pr_mismatch` leads to `development.waiting_human`.",
        "From `development.waiting_ci` only, where the development PR is observed.",
        ("development.waiting_ci", "development.waiting_human"),
        edges=(("development.waiting_ci", "record_pr_mismatch"),),
        highlighted=(("development.waiting_ci", "record_pr_mismatch"),),
    ),
    Item(
        "Admission override against a park or close decision",
        "Which plan decisions a recorded `admission_override` overrides.",
        "A decision park only: with a recorded override, `admit_development` accepts a "
        "verified plan that decides park. A verified decision close still takes "
        "`close_planning`, and the reply states that the override was not applied.",
        ("planning.agent_running", "development.fix_needed", "parked.idle", "closed.idle"),
        edges=(("planning.agent_running", "admit_development"),
               ("planning.agent_running", "park_planning"),
               ("planning.agent_running", "close_planning"),),
        highlighted=(("planning.agent_running", "admit_development"),
               ("planning.agent_running", "close_planning"),),
    ),
    Item(
        "Resume after a reviewer was answered",
        "Where the resume leads when the pending action was to answer the reviewer.",
        "Two verbs. `resume_upstream_review` leads to `upstream_review.waiting_ci_or_review` when the "
        "pending action is `pr_closed_unmerged` (the PR is observed open again), "
        "`answer_reviewer`, or `upstream_head_changed`, and clears the pending feedback: "
        "every resume that requests a task again keeps the pending feedback; "
        "`resume_upstream_review` is the one resume that clears it, because a human answered "
        "it (the other two pending actions are entered from `upstream_review.waiting_ci_or_review`, "
        "which holds none). `resume_upstream_revision` leads to `upstream_review.fix_needed` "
        "only when a revision task failed: dispatch, a task, or budget exhaustion. "
        "`record_upstream_ci_failure` fires once per head and CI run, so the failure that was "
        "answered does not request a revision again.",
        ("upstream_review.waiting_ci_or_review", "upstream_review.fix_needed",
         "upstream_review.agent_running", "upstream_review.waiting_human"),
        edges=(("upstream_review.waiting_ci_or_review", "record_upstream_ci_failure"),
               ("upstream_review.agent_running", "require_reviewer_answer"),
               ("upstream_review.waiting_human", "resume_upstream_review"),
               ("upstream_review.waiting_human", "resume_upstream_revision")),
        highlighted=(("upstream_review.waiting_ci_or_review", "record_upstream_ci_failure"),
                     ("upstream_review.waiting_human", "resume_upstream_review"),
                     ("upstream_review.waiting_human", "resume_upstream_revision")),
    ),
    Item(
        "The revision rule as checked",
        "Which rows count as invalidating requested or approved work.",
        "The rule stays derived from the effects: a resume, a generation bump, a fresh task, "
        "a change of scope, feedback, refresh, handoff request, approval, or clean head, "
        "a recorded head change (observed, or read back by a Result), and a rejected Result "
        "after which the same task is due again. "
        "Under it `discard_stale_patch` bumps and `park_planning` does not, because a park "
        "is a stop and the restart bumps.",
        ("planning.agent_running", "parked.idle", "development.agent_running",
         "development.fix_needed"),
        edges=(("planning.agent_running", "park_planning"),
               ("development.agent_running", "discard_stale_patch")),
        highlighted=(("planning.agent_running", "park_planning"),
                     ("development.agent_running", "discard_stale_patch")),
    ),
    Item(
        "The rerun counter after a resume of interrupted CI",
        "Whether the resume of a wait entered with `ci_interrupted` starts `test_reruns` "
        "again for the head.",
        "It does: `resume_ci` in `development.waiting_human` and `resume_handoff` in "
        "`handoff.waiting_human`. The rule has "
        "no exception: every exhaustion that leads to a human wait names its counter in "
        "`pending_human_action.counter`, and every resume from that wait starts exactly that "
        "counter again. This holds for the budgets spent on infrastructure failures too: "
        "`failed_tasks`, `github_failures`, and "
        "`test_reruns`. `require_provisioning_intervention` names `github_failures` "
        "when that budget is the cause and no counter for its other causes. The check "
        "verifies the rule for every exhaustion and every resume.",
        ("development.waiting_ci", "development.waiting_human", "handoff.preparing",
         "handoff.waiting_human"),
        edges=(("development.waiting_ci", "exhaust_test_reruns"),
               ("development.waiting_human", "resume_ci"),
               ("handoff.preparing", "exhaust_test_reruns"),
               ("handoff.waiting_human", "resume_handoff"),
               ("handoff.preparing", "exhaust_github_failures")),
        highlighted=(("development.waiting_human", "resume_ci"),
                     ("handoff.waiting_human", "resume_handoff")),
    ),
    Item(
        "The first patch after a rejected proposal",
        "Which verb requests a task when a proposal was rejected before the head had any CI "
        "evidence.",
        "`request_patch`: a rejected proposal records no failing CI job for the head. "
        "`request_patch` charges `task_total` and requires that `failed_tasks` remains; it does "
        "not charge `failed_tasks`.",
        ("development.fix_needed", "development.agent_running", "development.waiting_human"),
        edges=(("development.fix_needed", "request_patch"),
               ("development.agent_running", "reject_patch_proposal"),
               ("development.fix_needed", "request_repair"),
               ("development.fix_needed", "exhaust_failed_tasks")),
        highlighted=(("development.fix_needed", "request_patch"),
                     ("development.agent_running", "reject_patch_proposal")),
    ),
    Item(
        "Exhaustion of `task_total` found while a task is running",
        "Whether the resume after `exhaust_failed_tasks` starts `task_total` again when "
        "`task_total` was the exhausted budget.",
        "It does. When a task retry cannot be allocated because `task_total` is exhausted, "
        "`exhaust_failed_tasks` records `pending_human_action.counter=task_total`, and one "
        "resume starts it again, in planning, development, and upstream review. When "
        "`failed_tasks` itself is exhausted, it names `failed_tasks`. The slice shows "
        "planning and development; in upstream review `resume_upstream_revision` does the "
        "same.",
        ("planning.agent_running", "planning.waiting_human", "planning.idle",
         "development.agent_running", "development.waiting_human", "development.fix_needed"),
        edges=(("planning.agent_running", "exhaust_failed_tasks"),
               ("planning.waiting_human", "resume_planning"),
               ("development.agent_running", "exhaust_failed_tasks"),
               ("development.waiting_human", "resume_development")),
        highlighted=(("planning.agent_running", "exhaust_failed_tasks"),
                     ("planning.waiting_human", "resume_planning"),
                     ("development.agent_running", "exhaust_failed_tasks"),
                     ("development.waiting_human", "resume_development")),
    ),
    Item(
        "Names and values chosen for the settled items",
        "Names and values the decisions left open.",
        "They stay. `test_reruns` allows as many reruns per head as "
        "`retries.test_reruns` (2), without a free first one. Its "
        "exhaustion verb is `exhaust_test_reruns`; the resume verb is `resume_ci` in "
        "`development.waiting_human` and `resume_handoff` in `handoff.waiting_human`. The pending "
        "actions of "
        "the handoff wait are `upstream_branch_failed`, `upstream_branch_blocked`, "
        "`submission_comment_failed`, `ci_interrupted`, and those of the rewrite task "
        "(`task_budget_exhausted`, `task_failed`). An exhaustion names its "
        "counter in `pending_human_action.counter`.",
        ("handoff.preparing", "handoff.waiting_human"),
        edges=(("handoff.preparing", "exhaust_github_failures"),
               ("handoff.preparing", "rerun_interrupted_ci"),
               ("handoff.preparing", "exhaust_test_reruns"),
               ("handoff.waiting_human", "resume_handoff")),
        highlighted=(("handoff.preparing", "rerun_interrupted_ci"),
                     ("handoff.preparing", "exhaust_test_reruns"),
                     ("handoff.waiting_human", "resume_handoff")),
    ),
    Item(
        "Exhaustion of `task_total` found when a development task is due",
        "Where `task_total` exhaustion leads when it is found at `development.fix_needed`.",
        "To the human wait, as in the other phases. At `development.fix_needed`, exhaustion of "
        "`task_total` takes `exhaust_task_total` to `development.waiting_human` with "
        "`pending_human_action.counter=task_total`, and one resume starts it again. "
        "`exhaust_failed_tasks` leads to the same wait for `failed_tasks` "
        "only, and names it. The reply at exhaustion states the number of "
        "task allocations spent and names both `/upstreaming resume` and `/upstreaming park`. "
        "The guards of `request_patch`, `request_repair`, "
        "`exhaust_failed_tasks`, and `exhaust_task_total` are mutually exclusive, and the "
        "check verifies it: the first three require that `task_total` remains.",
        ("development.fix_needed", "development.agent_running", "development.waiting_human",
         "parked.idle"),
        edges=(("development.fix_needed", "request_patch"),
               ("development.fix_needed", "request_repair"),
               ("development.fix_needed", "exhaust_failed_tasks"),
               ("development.fix_needed", "exhaust_task_total"),
               ("development.waiting_human", "resume_development"),
               ("development.waiting_human", "park_contribution")),
        highlighted=(("development.fix_needed", "exhaust_task_total"),
                     ("development.fix_needed", "exhaust_failed_tasks"),
                     ("development.waiting_human", "resume_development")),
    ),
    Item(
        "Pending feedback and the task that answers it",
        "Which row clears `pending_feedback_evidence_ids` in development and upstream review.",
        "The task request carries the pending feedback ids present at allocation, in "
        "`active_task.feedback_evidence_ids`. `record_pushed_patch` clears exactly those "
        "ids, and `record_pushed_revision` does the same in upstream review; feedback "
        "recorded while the task ran stays pending. `reject_patch_proposal`, "
        "`reject_pushed_patch`, `reject_pushed_revision`, "
        "`discard_stale_patch`, `record_head_change`, and both refresh verbs keep the pending "
        "feedback, and every resume that requests a task again keeps the pending feedback; "
        "`resume_upstream_review` is the one resume that clears it, because a human answered "
        "it. A fresh task for the same task carries the same ids. A task "
        "that carries feedback cannot take `request_ci_rerun`: that outcome counts as "
        "`reject_patch_proposal`. The check verifies each of these.",
        ("development.fix_needed", "development.agent_running", "development.waiting_ci"),
        edges=(("development.waiting_ci", "record_actionable_review"),
               ("development.fix_needed", "request_patch"),
               ("development.fix_needed", "request_repair"),
               ("development.agent_running", "record_pushed_patch"),
               ("development.agent_running", "reject_patch_proposal"),
               ("development.agent_running", "discard_stale_patch"),
               ("development.agent_running", "request_ci_rerun")),
        highlighted=(("development.agent_running", "record_pushed_patch"),
                     ("development.agent_running", "request_ci_rerun"),
                     ("development.agent_running", "reject_patch_proposal")),
    ),
    Item(
        "An actionable review at the submission gate",
        "How a review on the candidate head is recorded when it leaves "
        "`handoff.awaiting_submission`.",
        "By its own row. `record_actionable_review` leads from `handoff.awaiting_submission` "
        "to `development.fix_needed`: it bumps the revision once, sets "
        "`pending_feedback_evidence_ids`, and clears `clean_head_sha`, `handoff_request`, and "
        "`pending_human_action`. `return_for_repair` from the gate keeps the CI failure cause "
        "only and sets `last_ci_evidence_id`. The two guards are exclusive: a CI failure on "
        "the candidate head applies first, and a review observed with it is recorded in the "
        "same observation by `record_actionable_review` in `development.fix_needed`, so the "
        "repair task carries both. That row also records a review posted on the recorded "
        "head while a task is due.",
        ("handoff.awaiting_submission", "development.fix_needed", "development.agent_running"),
        edges=(("handoff.awaiting_submission", "return_for_repair"),
               ("handoff.awaiting_submission", "record_actionable_review"),
               ("development.fix_needed", "record_actionable_review"),
               ("development.fix_needed", "request_patch"),
               ("development.fix_needed", "request_repair")),
        highlighted=(("handoff.awaiting_submission", "return_for_repair"),
                     ("handoff.awaiting_submission", "record_actionable_review"),
                     ("development.fix_needed", "record_actionable_review")),
    ),
    Item(
        "A question on the development PR is answered by the worker",
        "What a comment on the development PR that asks a question does, in development and "
        "while the contribution waits for `submit-upstream`.",
        "Trusted code no longer sorts the comments of the development PR by their words: every "
        "authorized comment is review feedback (`record_actionable_review`), and the worker of "
        "the task that carries it judges whether it asks a question or a change. A change is "
        "made in a patch, which also answers the questions of the same task "
        "(`record_pushed_patch`). When every item asks a question, the worker answers each one "
        "and changes nothing; its run posts the answers under the comments, "
        "and `answer_feedback` returns to `development.waiting_ci` with the head, the revision "
        "and the CI evidence kept and nothing charged, so a head whose tests passed is "
        "nominated again. `record_explanation` is left to the upstream PR, where a human "
        "answers the reviewers.",
        ("handoff.awaiting_submission", "development.fix_needed", "development.agent_running",
         "development.waiting_ci"),
        edges=(("handoff.awaiting_submission", "record_actionable_review"),
               ("development.fix_needed", "request_patch"),
               ("development.agent_running", "answer_feedback"),
               ("development.agent_running", "record_pushed_patch"),
               ("development.waiting_ci", "nominate_for_handoff")),
        highlighted=(("development.agent_running", "answer_feedback"),),
    ),
    Item(
        "Where the rerun counts of a head are kept",
        "Which record field holds the count of `test_reruns`.",
        "`budget.reruns = {head_sha, count}`, for the current head only. It starts "
        "again whenever the recorded head changes: on `record_pushed_patch`, "
        "`record_head_change`, and `confirm_clean_head`. `request_ci_rerun` and "
        "`rerun_interrupted_ci` both count in `count`, and the resume of a wait that names "
        "`test_reruns` (`resume_ci`, `resume_handoff`) starts it "
        "again. A count recorded for another head is a count of zero for the current one.",
        ("development.agent_running", "development.waiting_ci", "development.waiting_human",
         "handoff.preparing"),
        edges=(("development.agent_running", "record_pushed_patch"),
               ("development.agent_running", "request_ci_rerun"),
               ("development.waiting_ci", "record_head_change"),
               ("development.waiting_ci", "rerun_interrupted_ci"),
               ("development.waiting_ci", "exhaust_test_reruns"),
               ("development.waiting_human", "resume_ci"),
               ("handoff.preparing", "confirm_clean_head"),
               ("handoff.preparing", "rerun_interrupted_ci")),
        highlighted=(("development.agent_running", "record_pushed_patch"),
                     ("development.waiting_ci", "record_head_change"),
                     ("handoff.preparing", "confirm_clean_head")),
    ),
    Item(
        "The budget of a repair driven only by review feedback",
        "Which row requests a repair when no CI job failed.",
        "The failing CI job recorded for the head decides the row, never a budget. In development, `request_repair` is guarded by that, and `request_patch` by "
        "its complement: it covers the first patch, a rejected proposal, and a repair driven "
        "only by feedback, and charges `task_total` only. In upstream review, "
        "`request_upstream_revision` keeps the failing-job guard, and "
        "`request_review_revision` covers a revision driven only by feedback and charges "
        "`task_total` only. All four require that `failed_tasks` remains, so in each "
        "state exactly one of the rows applies; the check verifies it.",
        ("development.fix_needed", "development.agent_running", "upstream_review.fix_needed",
         "upstream_review.agent_running", "upstream_review.waiting_human"),
        edges=(("development.fix_needed", "request_patch"),
               ("development.fix_needed", "request_repair"),
               ("upstream_review.fix_needed", "request_upstream_revision"),
               ("upstream_review.fix_needed", "request_review_revision"),
               ("upstream_review.fix_needed", "exhaust_failed_tasks")),
        highlighted=(("development.fix_needed", "request_patch"),
                     ("upstream_review.fix_needed", "request_review_revision")),
    ),
    Item(
        "A proposal before the fork exists",
        "Whether a patch task can be requested before the fork exists.",
        "It cannot. The fork and the development branch exist before planning: "
        "`provision_fork` is the only row that leaves the request for planning, and every "
        "state from planning on requires the fork. A patch task is requested only from "
        "`development.fix_needed`, which is entered by `admit_development`. The guard of "
        "`request_patch` is write admission only. The checks on `scope_paths` and "
        "`scope_coverage_complete` are a guard of `admit_development`, so an incomplete patch "
        "scope is refused before a patch task is due. A stop clears the requested task, so a "
        "Result that arrives after it is not folded.",
        ("queued.provisioning",
         "planning.idle",
         "planning.agent_running",
         "development.fix_needed",
         "development.agent_running",
         "development.fix_needed+paused"),
        edges=(("queued.provisioning", "provision_fork"),
               ("planning.agent_running", "admit_development"),
               ("development.fix_needed", "request_patch"),
               ("development.agent_running", "pause"),),
        highlighted=(("queued.provisioning", "provision_fork"),
               ("development.fix_needed", "request_patch"),),
    ),
    Item(
        "When a planning run decides close",
        "When a plan may decide close, and who confirms it.",
        "Only when no riscv64 work is needed because PyPI already serves riscv64 for the latest "
        "release of every distribution of the request: a riscv64 wheel, or pure-Python wheels "
        "only. The reconciler reads PyPI itself before it takes `close_planning` and sets "
        "`terminal_reason` `already_released` when a riscv64 wheel is published, else "
        "`no_work`; a close that PyPI does not confirm takes `reject_plan` within "
        "`failed_tasks`. PyPI is the one registry a close is confirmed from: each PyPI "
        "project must name the upstream repository, and a project that is not released on "
        "PyPI is parked with the evidence that riscv64 is served. Every other reason to stop "
        "is a park, which a human can restart with `/upstreaming refresh`.",
        ("planning.agent_running", "planning.idle", "planning.waiting_human",
         "closed.idle"),
        edges=(("planning.agent_running", "close_planning"),
               ("planning.agent_running", "reject_plan"),
               ("planning.agent_running", "exhaust_failed_tasks")),
        highlighted=(("planning.agent_running", "close_planning"),
                     ("planning.agent_running", "reject_plan"),
                     ("planning.agent_running", "exhaust_failed_tasks")),
    ),
    Item(
        "Trusted CI rerun",
        "Which credential reruns the jobs of a fork's workflow run, how a rerun is recorded, "
        "and which row applies when it fails.",
        "No new workflow. A failure the repair worker reports not "
        "caused by the patch (`no_change`) is rerun by the worker run itself, which requests "
        "the rerun with a token of its own for the one verified fork, bound to the exact head "
        "and attempt. Interrupted CI is "
        "rerun by the controller itself, in `development.waiting_ci` and in "
        "`handoff.preparing`, in the pass after `rerun_interrupted_ci` recorded the rerun "
        "(`ci_rerun`), with a token of the destination App for the one fork. The rerun is "
        "confirmed by the read-back of the new run attempt (`ci_rerun_recorded`, beside the "
        "table); the attempt is a monotonic counter, so every pass reads it first and a "
        "rerun is never requested twice. `request_ci_rerun` is taken only once "
        "the rerun is read back or nothing needed rerunning; a rerun that is refused or not "
        "read back, and a `no_change` Result without the receipt, leaves the task without a "
        "usable Result (`allocate_task_retry`, then `exhaust_failed_tasks`), and a moved head takes "
        "`discard_stale_patch`. A failed interrupted rerun fires no row: the next observation "
        "takes `rerun_interrupted_ci` again within `test_reruns`, then "
        "`exhaust_test_reruns`; no rerun is requested for a paused contribution. "
        "The wait after `request_ci_rerun` has no pending action "
        "and no reminder; CI ends it. `resume_ci` requests nothing: it restarts "
        "`test_reruns`, and the first observation after it reruns. Interrupted means a "
        "required job that was cancelled (in development a cancel is a failure for the repair "
        "worker instead, `record_ci_cancelled`), or a blocking job that failed with a runner-loss "
        "annotation, so a head whose CI the gate would read as failed is never nominated; "
        "`timed_out` "
        "and every other executed failure are real failures and win over a rerun. Only "
        "`development.waiting_ci` and `handoff.preparing` classify lost runners. Each run is rerun with "
        "`rerun-failed-jobs`, at most 5 runs per request, and a rerun reserves no runner "
        "capacity. The repair attempt charged at allocation is not refunded.",
        ("development.agent_running", "development.waiting_ci", "development.waiting_human",
         "development.fix_needed"),
        edges=(("development.agent_running", "request_ci_rerun"),
               ("development.agent_running", "allocate_task_retry"),
               ("development.agent_running", "exhaust_failed_tasks"),
               ("development.agent_running", "discard_stale_patch"),
               ("development.waiting_ci", "rerun_interrupted_ci"),
               ("development.waiting_ci", "exhaust_test_reruns"),
               ("development.waiting_ci", "record_ci_failure"),
               ("development.waiting_human", "resume_ci")),
        highlighted=(("development.agent_running", "request_ci_rerun"),
                     ("development.waiting_ci", "rerun_interrupted_ci"),
                     ("development.waiting_ci", "exhaust_test_reruns")),
    ),
    Item(
        "Pending feedback when CI passes",
        "What happens in `development.waiting_ci` when CI passes on the exact head while "
        "actionable feedback is still pending (after a push while a task was due for a review, or "
        "feedback the task of the pushed head did not carry).",
        "`return_for_feedback` leads to `development.fix_needed`: it records the passing CI "
        "evidence, keeps the revision and the pending feedback, and `request_patch` then "
        "requests a repair that carries the feedback. A head change never clears pending "
        "feedback; only an accepted pushed Result does. The guards of `nominate_for_handoff` and "
        "`return_for_feedback` are exclusive, and the check verifies that every state that "
        "blocks a nomination on pending feedback has such a row.",
        ("development.fix_needed", "development.waiting_ci", "development.agent_running",
         "handoff.awaiting_submission"),
        edges=(("development.fix_needed", "record_head_change"),
               ("development.waiting_ci", "return_for_feedback"),
               ("development.waiting_ci", "nominate_for_handoff"),
               ("development.fix_needed", "request_patch"),
               ("development.agent_running", "record_pushed_patch")),
        highlighted=(("development.waiting_ci", "return_for_feedback"),),
    ),
    Item(
        "A pushed patch that fails a check made after the push",
        "What a Result whose patch is on the branch but fails a check made after the push "
        "takes in `development.agent_running`.",
        "The worker run pushes its commits before trusted code checks them, so a failed check "
        "cannot hold the push back. The controller reads the branch head and compares it with "
        "the head the Result names. When they match and the checks made on the pushed head "
        "pass (the review loop ended with no P0 finding open, the reviewer launches bear out "
        "its rounds, the riscv64 reproduction is recorded, and the commits meet the commit "
        "rules and the admitted scope), `record_pushed_patch` is taken. When one fails, "
        "`reject_pushed_patch` leads to `development.fix_needed`: it records the pushed head "
        "in `fork.head_sha` and starts its rerun counts, so the head is not taken for a human "
        "push, charges `failed_tasks`, keeps the pending feedback, and stores the report with "
        "the reason as `worker_report` evidence for the repair. A Result that pushed nothing "
        "takes `reject_patch_proposal`, a branch that moved away takes `discard_stale_patch`, "
        "and a push that did not land leaves the task without a usable Result "
        "(`allocate_task_retry`, then `exhaust_failed_tasks`). Upstream review does the same with "
        "`reject_pushed_revision`, which records `upstream_pr.head_sha`.",
        ("development.agent_running", "development.waiting_ci", "development.waiting_human",
         "development.fix_needed", "upstream_review.agent_running",
         "upstream_review.fix_needed"),
        edges=(("development.agent_running", "record_pushed_patch"),
               ("development.agent_running", "reject_pushed_patch"),
               ("development.agent_running", "reject_patch_proposal"),
               ("development.agent_running", "discard_stale_patch"),
               ("development.agent_running", "allocate_task_retry"),
               ("development.agent_running", "exhaust_failed_tasks"),
               ("upstream_review.agent_running", "reject_pushed_revision")),
        highlighted=(("development.agent_running", "reject_pushed_patch"),
                     ("upstream_review.agent_running", "reject_pushed_revision")),
    ),
    Item(
        "A CI failure on the clean head",
        "What a blocking CI failure on the clean head of the upstream branch records when it returns the "
        "contribution to development.",
        "Its evidence. `return_for_repair` from `handoff.preparing` sets `last_ci_evidence_id` "
        "to the failing evidence of the clean head. When the clean head is another commit than "
        "the development head, that evidence names the candidate head it was built from "
        "(`ci.candidate_head_sha`), so the failing job is the job of the head and "
        "`request_repair` names it. A moved upstream branch has no CI verdict and keeps "
        "the recorded evidence of the candidate head. So does a reviewed series that does not "
        "rebuild and a lease conflict on the upstream branch: the build of the upstream branch "
        "reads no CI.",
        ("handoff.preparing", "development.fix_needed", "development.agent_running"),
        edges=(("handoff.preparing", "return_for_repair"),
               ("development.fix_needed", "request_repair")),
        highlighted=(("handoff.preparing", "return_for_repair"),
                     ("development.fix_needed", "request_repair")),
    ),
    Item(
        "A moved upstream branch before the package is posted",
        "What a package attempt in `handoff.preparing` takes when its final check "
        "finds that the upstream branch no longer resolves to the clean head (moved, deleted, or "
        "renamed). The package step had no row for it, so the attempt failed as an infrastructure "
        "failure and ended in a human wait whose resume led to the same step.",
        "`return_for_repair` to `development.fix_needed`, guarded by the upstream branch of the fork not "
        "resolving to the clean head: the one row every step of `handoff.preparing` takes "
        "for it. Nothing is posted and nothing is written to the upstream branch. The row "
        "bumps the revision, clears the handoff fields, and keeps the recorded CI evidence, "
        "since a moved branch has no CI verdict; it counts no failed call. "
        "The effect reads the upstream branch itself before it posts and reports `moved`; "
        "a branch that cannot be read is a failed call, counted in `github_failures` (then "
        "`exhaust_github_failures`). A missing branch counts as moved only when the fork is "
        "read under its recorded repository id.",
        ("handoff.preparing", "development.fix_needed", "handoff.waiting_human"),
        edges=(("handoff.preparing", "return_for_repair"),
               ("handoff.preparing", "exhaust_github_failures"),),
        highlighted=(("handoff.preparing", "return_for_repair"),),
    ),
    Item(
        "Series requirements of the plan are met before nomination",
        "Whether a contribution-policy item of the plan that needs a change to the series (for "
        "example a changelog entry) blocks the nomination for handoff, or is requested as "
        "a development task. Before, nothing checked it until the submission rewrite and its "
        "review, which sent the series back after a human had asked for `submit-upstream`.",
        "It is requested as a development task. A plan of schema version 4 records its "
        "measurable items as `contribution_guidelines.series_requirements`, each a path the "
        "non-debug commits of the series must change, and each path is one of the plan's "
        "`allowed_paths`. When CI passes on the exact head without pending feedback, the "
        "observation reads the changed paths of the series once: `nominate_for_handoff` "
        "requires every requirement met (or none recorded, or a series too large to read, "
        "which the event says), and `return_for_feedback` leads to "
        "`development.fix_needed` otherwise. That row records the passing CI evidence, records "
        "the unmet requirements as `series_requirements` evidence, sets it as pending feedback, "
        "and bumps the revision; `request_patch` then requests a repair that carries it, and "
        "the trusted worker gate rejects a patch whose non-debug commits still do not change a "
        "matching path while the fork head is the head the evidence names. No budget is "
        "charged by the row: the task is bounded by `failed_tasks` and `task_total`, then a "
        "human wait. Qualitative items stay with the submission "
        "rewrite and its review loop (`reject_submission_rewrite`). A "
        "plan of an earlier version records none. The check verifies that every state that "
        "blocks a nomination on the requirements has such a row.",
        ("development.waiting_ci", "development.fix_needed", "development.agent_running",
         "handoff.awaiting_submission"),
        edges=(("development.waiting_ci", "nominate_for_handoff"),
               ("development.waiting_ci", "return_for_feedback"),
               ("development.fix_needed", "request_patch"),
               ("development.agent_running", "reject_patch_proposal"),
               ("development.agent_running", "record_pushed_patch")),
        highlighted=(("development.waiting_ci", "nominate_for_handoff"),
                     ("development.waiting_ci", "return_for_feedback")),
    ),
    Item(
        "Result of a completed run",
        "When the completed run of a task is without a usable Result. The run completes once "
        "its `push` (or `record`) job uploaded the `porting-publication` artifact, and "
        "`failed_tasks` allows a single retry, so a tick that read the run before its "
        "artifact was collected must not retry a healthy task.",
        "A completed run is without a usable Result when a Result collected in the tick "
        "names the task and left it requested, when the run ended or is gone without an "
        "unexpired `porting-publication` artifact, or when the artifact of the ended run was "
        "not collected within 60 minutes of the end of the run. A launched task whose run is "
        "not listed 30 minutes after the launch never started, and is recovered the same "
        "way. While the run has not ended, or was not read in the tick, nothing is decided "
        "and nothing is charged: the wait is derived from the run each tick, with no new "
        "state, flag or deadline, and GitHub's job timeouts bound it. The event of "
        "`allocate_task_retry` or `exhaust_failed_tasks` names `worker_run`, `run_conclusion` "
        "and `result`. A Result collected after the retry still takes `record_late_effect`. "
        "The same reading applies in `planning.agent_running` and "
        "`upstream_review.agent_running`.",
        ("development.agent_running", "development.waiting_human", "handoff.preparing",
         "handoff.waiting_human"),
        edges=(
            ("development.agent_running", "allocate_task_retry"),
            ("development.agent_running", "exhaust_failed_tasks"),
            ("development.agent_running", "record_late_effect"),
            ("handoff.preparing", "allocate_task_retry"),
            ("handoff.preparing", "exhaust_failed_tasks"),
            ("handoff.preparing", "record_late_effect"),
        ),
        highlighted=(
            ("development.agent_running", "allocate_task_retry"),
            ("development.agent_running", "exhaust_failed_tasks"),
            ("development.agent_running", "record_late_effect"),
            ("handoff.preparing", "allocate_task_retry"),
            ("handoff.preparing", "exhaust_failed_tasks"),
            ("handoff.preparing", "record_late_effect"),
        ),
    ),
    Item(
        "Where the development PR is opened",
        "Which rows of the table open the development PR of a pushed head and start its CI, "
        "and what happens when the calls never return a matching read-back.",
        "Two rows, with no state or record field of their own. In its pass before the tick, "
        "the controller reads the development branch and its open PRs, opens the PR when none "
        "carries this contribution's marker, configures the inherited workflows, and reads "
        "the PR back; the matching read-back takes `open_development_pr`, which records "
        "`fork.pr_number`. An open PR of the development branch that carries the marker, of "
        "any revision or head, is adopted, so a PR an earlier failed call left is never "
        "opened twice. A failed call takes no row and is counted in `github_failures`; at the "
        "limit `exhaust_github_failures` leads to `development.waiting_human` with "
        "`development_pr_not_opened`, and `resume_development` returns to "
        "`development.fix_needed` with a new revision and starts `github_failures` again. A "
        "record that waits for CI without a PR takes the same rows from "
        "`development.waiting_ci`, and `record_pr_mismatch` when its head is the base. CI on a "
        "recorded PR whose head got no workflow run is started once per head, by closing and "
        "reopening the PR (`ci_bootstrap_recorded`, beside the table); it is not counted in "
        "`github_failures`. Nothing is opened or started for a paused contribution.",
        ("development.agent_running", "development.waiting_ci", "development.waiting_human",
         "development.fix_needed"),
        edges=(("development.agent_running", "record_pushed_patch"),
               ("development.waiting_ci", "open_development_pr"),
               ("development.waiting_human", "resume_ci"),
               ("development.waiting_human", "resume_development"),),
        highlighted=(("development.waiting_ci", "open_development_pr"),
                     ("development.waiting_human", "resume_ci"),),
    ),
    Item(
        "A human's statement about a remote effect",
        "Whether a human can close a remote effect by stating its outcome.",
        "No. The controller reads every remote effect back itself, so the table takes no "
        "statement about one, and no command states the outcome of an effect. A human who corrected what kept an effect "
        "from being made resumes the wait, and the next pass reads what exists and writes "
        "only what is absent. Fork provisioning follows the same rule, and `park` and "
        "`resume` apply in its wait at once.",
        ("development.waiting_human", "development.fix_needed", "handoff.waiting_human",
         "handoff.preparing"),
        edges=(("development.waiting_human", "resume_development"),
               ("handoff.waiting_human", "resume_handoff")),
        highlighted=(("development.waiting_human", "resume_development"),
                     ("handoff.waiting_human", "resume_handoff"),),
    ),
    Item(
        "When planning begins",
        "When does a request in `queued.idle` take `begin_provisioning`, when does planning "
        "begin, and can the request still be withdrawn while it waits?",
        "`begin_provisioning` is taken in the first tick that processes the bound request "
        "while it is not paused. A later pass creates the fork from `queued.provisioning`, "
        "and `provision_fork` leads to `planning.idle`, never in the commit that allocates "
        "the task: `dispatch_planning` or "
        "`exhaust_task_total` is taken from `planning.idle` in a later tick, as decision 14 "
        "states. A request that waits for its planning task waits in `planning.idle`, where "
        "`withdraw_request` applies with the same guards as before planning (intake label "
        "removed, no task requested, no plan, no refresh recorded), so removing the intake "
        "label still withdraws it; the fork it got is left as it is. This completes decision "
        "14.",
        ("queued.idle",
         "queued.provisioning",
         "planning.idle",
         "planning.agent_running",
         "closed.idle"),
        edges=(("queued.idle", "begin_provisioning"),
               ("queued.provisioning", "provision_fork"),
               ("planning.idle", "dispatch_planning"),
               ("queued.idle", "withdraw_request"),
               ("queued.provisioning", "withdraw_request"),
               ("planning.idle", "withdraw_request"),),
        highlighted=(("queued.idle", "begin_provisioning"),
               ("planning.idle", "withdraw_request"),),
    ),
    Item(
        "What `failed_tasks` counts and what starts it again",
        "Which outcomes charge `failed_tasks`, and what starts it again?",
        "Every rejected or blocked worker outcome (`reject_patch_proposal`, and "
        "`reject_pushed_patch` or `reject_pushed_revision` for a pushed head that failed a "
        "check made after the push) charges "
        "`failed_tasks`, whatever `progress` the proposal reports: that field is the worker's "
        "own untrusted claim, and letting it stop the streak would let a worker extend its own "
        "retries without bound. An accepted pushed Result starts `failed_tasks` "
        "again as an effect of its row (`record_pushed_patch`, "
        "`record_pushed_revision`), which `lifecycle check` enforces; only "
        "`scope_paths` stays beside the row. The resume of a wait for `failed_tasks` starts it "
        "again too.",
        ("development.agent_running", "development.fix_needed",
         "development.waiting_ci", "upstream_review.agent_running",
         "upstream_review.waiting_ci_or_review"),
        edges=(("development.agent_running", "reject_patch_proposal"),
               ("development.agent_running", "reject_pushed_patch"),
               ("development.agent_running", "record_pushed_patch"),
               ("upstream_review.agent_running", "record_pushed_revision")),
        highlighted=(("development.agent_running", "reject_patch_proposal"),
                     ("development.agent_running", "record_pushed_patch")),
    ),
    Item(
        "The task a development allocation asks for",
        "What does a worker run asked for by `request_patch` or `request_repair` do?",
        "`request_repair` always asks for a repair (`development_repair`). `request_patch` "
        "asks for a repair when feedback is pending for the task to answer, and for a patch "
        "(`development_patch`) otherwise: it covers the first patch, the patch after a "
        "rejected proposal, and a repair driven only by review feedback. A refreshed plan "
        "that returns to the fork (`admit_development` after a refresh) with no failing CI "
        "job and no pending feedback has nothing to diagnose, so a patch against the new plan "
        "is the answer.",
        ("development.fix_needed", "development.agent_running", "planning.agent_running"),
        edges=(("development.fix_needed", "request_patch"),
               ("development.fix_needed", "request_repair"),
               ("planning.agent_running", "admit_development"),),
        highlighted=(("development.fix_needed", "request_patch"),),
    ),
    Item(
        "A command field its row does not read",
        "What happens to a command field that the row taken does not read?",
        "It is refused with the place where it applies, and the record is not changed; it is "
        "never ignored, since ignoring it would silently drop what the human asked for, for "
        "example a head they meant to bind. `class`, `paths` and `branch` apply only to a "
        "refresh from `parked.idle` that starts a generation (`restart_generation`); `head` "
        "applies only to a row guarded by the exact candidate head or the exact clean head.",
        ("parked.idle", "queued.idle"),
        edges=(("parked.idle", "restart_generation"),),
        highlighted=(("parked.idle", "restart_generation"),),
    ),
    Item(
        'A return to development keeps the approval',
        'Which handoff rows keep `handoff_approval` when the contribution returns to development?',
        "All of them except `retract_submission`. `reject_submission_rewrite` and `return_for_repair` of "
        "`handoff.preparing` clear the recorded steps (the rewrite, the clean head, and its CI evidence), "
        "`handoff_request`, and the pending action, and keep `handoff_approval`. A failed rewrite, a failed check, "
        "a P0 finding left open by its review loop, or an unusable Result never posts anything and never writes "
        "the upstream branch; the next `submit_upstream` replaces the approval.",
        ("handoff.preparing", "development.fix_needed"),
        edges=(("handoff.preparing", "reject_submission_rewrite"),
               ("handoff.preparing", "return_for_repair")),
        highlighted=(("handoff.preparing", "reject_submission_rewrite"),
                     ("handoff.preparing", "return_for_repair")),
    ),
    Item(
        'Where the commit messages of a series are read',
        'From what does each check read the commit messages of a series?',
        'The check made after the push reads the commit messages from the pushed commits of the worker run, and the submission check reads them from the rebuilt commits.',
        ("handoff.preparing",),
        edges=(('handoff.preparing', 'accept_submission_rewrite'),),
        highlighted=(('handoff.preparing', 'accept_submission_rewrite'),),
    ),
    Item(
        "The attempts of a handoff effect",
        "How are the attempts, the count, and the failures of the upstream branch write and "
        "of the submission package read?",
        "Each is made by the controller without a row, at most one effect per contribution in "
        "a pass and none while the contribution is paused. An attempt reads first: an "
        "upstream branch already at the rebuilt clean head, or a package comment that carries "
        "the marker of the approval, is recorded and nothing is written. A failed or unclear "
        "call takes no row and is counted in `github_failures`; at "
        "`retries.github_failures` the exhaustion row is taken, the "
        "resume starts the count again, and a pause does not. A reviewed series that does not "
        "rebuild, or a lease conflict on the upstream branch, is not counted: it takes "
        "`return_for_repair`, whatever the count, and a pull request open from the upstream "
        "branch, a missing development branch, or a development branch other than "
        "`riscv64-dev` takes `require_branch_intervention`.",
        ('handoff.preparing', 'handoff.waiting_human', 'development.fix_needed'),
        edges=(("handoff.preparing", "exhaust_github_failures"),
               ("handoff.preparing", "return_for_repair"),
               ("handoff.preparing", "require_branch_intervention"),),
        highlighted=(("handoff.preparing", "return_for_repair"),),
    ),
    Item(
        "CI of the clean head when the tree is the candidate's",
        'When is `accept_clean_head_ci` taken for a clean head that has the tree of the candidate head?',
        'CI is a function of the tree: when the reviewed series has the tree of the candidate head, the CI evidence of the candidate head is CI on the clean head, so `accept_clean_head_ci` can be taken in the tick that confirms the clean head, from the evidence already recorded.',
        ("handoff.preparing",),
        edges=(('handoff.preparing', 'confirm_clean_head'), ('handoff.preparing', 'accept_clean_head_ci')),
        highlighted=(('handoff.preparing', 'accept_clean_head_ci'),),
    ),
    Item(
        'The locked wait: the package, the author and the observations',
        'How are the package comment, the author of the upstream PR, and an observation that verifies nothing read in `handoff.waiting_upstream_pr`?',
        '`handoff_request.command_id` names the submission package comment, and the reminder links the comment the controller read back (`handoff_request.comment_url`). A compatible human author is a `User` account whose id is in `command_authority.actor_ids`; it need not be the human who requested the submission, and a draft pull request is open. An observation that does not verify the upstream PR is recorded by `record_audit_observation` once per distinct observation (fork head, failing candidates, several matching candidates); every reminder after it states the mismatch the observation of that tick finds.',
        ('handoff.waiting_upstream_pr', 'upstream_review.waiting_ci_or_review'),
        edges=(('handoff.waiting_upstream_pr', 'record_audit_observation'), ('handoff.waiting_upstream_pr', 'verify_upstream_pr')),
        highlighted=(('handoff.waiting_upstream_pr', 'record_audit_observation'), ('handoff.waiting_upstream_pr', 'verify_upstream_pr')),
    ),
    Item(
        "The release of a contribution without a PyPI contract",
        "How is a merged contribution released when no PyPI target contract is recorded?",
        "No record names a target contract, so a record without one is released on its own "
        "channel. One that lists `distributions` (a PyPI project) takes the first PyPI release "
        "after the merge whose tag contains the merge commit and that has a non-yanked wheel "
        "with `linux` and `riscv64` in a platform tag; one that lists none takes the first "
        "GitHub release of its upstream repository (`upstream.full_name`, not a URL of the plan) "
        "after the merge whose tag contains the merge commit (`compare/{merge}...{tag}` is "
        "`ahead` or `identical`) and that has an asset whose lowercased name contains `linux` "
        "and `riscv64`. `verify_release` is taken for it; a release that contains the merge "
        "and has none is recorded by `record_release_incomplete` once and does not block a "
        "newer one; with no GitHub release that contains the merge there is no row and no "
        "human wait, so `release_wait.idle` reads again on every run. A named contract keeps "
        "the PyPI matrix rows, and `release_contract_missing` remains for a named contract "
        "with no distribution or row. No row, state, or pending action is added. A record that "
        "waited for `release_contract_missing` with no target contract returns to "
        "`release_wait.idle` by a record migration with its own event, rather than by "
        "`resume_release_observation`: no human decides it, and a command would need every "
        "such record resumed by hand.",
        ("release_wait.idle", "release_wait.waiting_human", "released.idle"),
        edges=(("release_wait.idle", "record_release_incomplete"),
               ("release_wait.idle", "verify_release"),
               ("release_wait.waiting_human", "resume_release_observation")),
        highlighted=(("release_wait.idle", "record_release_incomplete"),
                     ("release_wait.idle", "verify_release")),
    ),
    Item(
        "The writers of one fork",
        "How do the trusted writers of a contribution fork keep out of each other's way?",
        "The controller writes a fork only in its tick job, whose concurrency group "
        "`porting-agent-controller` runs one reconciliation at a time and cancels none, so "
        "two effects of the controller never write one fork at once, and it creates the fork "
        "and the development branch before any other write. The other writer is the push job "
        "of a worker run. Nothing serializes it with the controller: its push and the write "
        "of the upstream branch each carry a lease on the exact head they expect, so a branch "
        "that moved fails the write instead of being overwritten. No row, budget, or record "
        "field is involved.",
        ("development.waiting_ci", "handoff.preparing"),
        edges=(("development.waiting_ci", "open_development_pr"),),
        highlighted=(("development.waiting_ci", "open_development_pr"),),
    ),
    Item(
        "Launches with several tasks in flight",
        "How are the runs of several tasks launched when several contributions have a task "
        "due?",
        "The controller launches the run of every task whose task file is committed, oldest "
        "request first, whatever the number of runs in flight: only the runners bound how "
        "many run at once. No row or budget changes; the launch is recorded in "
        "`active_task.launched_at`.",
        ("development.agent_running", "development.waiting_human"),
        edges=(("development.agent_running", "allocate_task_retry"),
               ("development.agent_running", "exhaust_failed_tasks")),
        highlighted=(("development.agent_running", "allocate_task_retry"),),
    ),
    Item(
        "Several Results and write tasks in one tick",
        "How does one tick fold the Results of several tasks and admit several write tasks?",
        "The Results folded in one tick now share the state commit: the folds may stage at "
        "most the commit limit less the share of the histories and a margin, a Result that "
        "would pass it is deferred (its artifact is collected again by the next tick, and "
        "task recovery charges nothing meanwhile), and the first fold of a tick is always "
        "taken. The collector lists the 100 newest runs of each workflow and does not "
        "download an artifact a record already holds as processed. Write tasks admitted in "
        "one tick count against the headroom of pending jobs, so several contributions due "
        "together cannot each be admitted against all of it. No row, budget, or record field "
        "changes.",
        ("planning.agent_running", "development.fix_needed", "development.agent_running"),
        edges=(("planning.agent_running", "admit_development"),
               ("development.fix_needed", "request_patch"),),
        highlighted=(("planning.agent_running", "admit_development"),
               ("development.fix_needed", "request_patch"),),
    ),
    Item(
        "The time a run waits for a runner is never charged",
        "Is a task charged when its run never started a job?",
        "A planner or worker run that ended with no job started (none of its jobs has a "
        "runner or a step), whatever its conclusion, is a failure of the pipeline. It is held "
        "and relaunched free after the backoffs of the other failures of the pipeline (30 "
        "minutes, 2 hours, 8 hours, at one version of the code), counts for no task, and a "
        "human or a change of the code releases the hold. A run that started a job and did "
        "not end, or was cancelled after it started, is decided as before. No row, budget, or "
        "record field changes.",
        ("development.agent_running",),
        edges=(("development.agent_running", "allocate_task_retry"),
               ("development.agent_running", "reallocate_after_pipeline_failure")),
        highlighted=(("development.agent_running", "reallocate_after_pipeline_failure"),),
    ),
    Item(
        "Tasks run in parallel across contributions",
        "How many tasks may be in flight at once?",
        "No cap applies to the tasks in flight: the controller allocates every contribution "
        "that is due, one task each, launches one run per task, and their Results fold in the "
        "same tick. Only the runners bound how many runs execute at once. One task per "
        "contribution, one writer per fork and the one fast-forward state commit do not "
        "change. No row, budget, or record field changes.",
        ("planning.idle", "planning.agent_running", "development.fix_needed",
         "development.agent_running"),
        edges=(("planning.idle", "dispatch_planning"),
               ("development.fix_needed", "request_patch")),
        highlighted=(("planning.idle", "dispatch_planning"),
                     ("development.fix_needed", "request_patch")),
    ),
    Item(
        "A renamed upstream repository is followed",
        "What does a contribution do when its upstream repository is renamed or transferred?",
        "GitHub keeps the repository id across a rename or a transfer and answers for it "
        "under the new name. When the id is the recorded one (or none is bound yet), the "
        "record follows: `upstream.full_name` becomes the new name, written beside the rows "
        "(`upstream_renamed`). The contribution id, its project, its tracking issue and its "
        "fork keep their names; the tracking issue number, not the name, identifies the "
        "contribution. `require_renamed_upstream` and the wait it entered are removed: a "
        "renamed repository is no failure. Another id is a changed identity, as before "
        "(`pause_on_identity_change`).",
        ("queued.idle", "queued.provisioning"),
        edges=(("queued.idle", "begin_provisioning"),),
        highlighted=(("queued.idle", "begin_provisioning"),),
    ),
    Item(
        "A refresh leaves the handoff wait",
        "How does a person leave `handoff.waiting_human` when the submission cannot go on from the "
        "approved series?",
        "A clean head whose tree no CI ran on (a debug commit changed more than workflow files) "
        "and whose required workflow cannot be dispatched waits with `clean_head_ci_missing`, and "
        "a resume asks again at once. The only way out was a park and a refresh, a whole new "
        "generation. `/upstreaming refresh` now takes `refresh_planning` there too, as in the "
        "other handoff states: the exact revision, no requested task (the table leaves none in "
        "this wait), and a recorded development PR and head, whatever the pending action, also "
        "while paused. It needs no exact head, since a clean head may not be recorded. The "
        "upstream branch is left as it is, so the controller reads the open pull requests from "
        "it, upstream and in the fork, while the contribution waits, and the refresh is refused "
        "while one is open or when the read failed: a person may be submitting from it. Every "
        "refresh now clears everything the handoff recorded, the dispatch of CI on the clean "
        "head, the start of its wait and a recorded rerun included.",
        ("handoff.preparing", "handoff.waiting_human", "queued.idle"),
        edges=(("handoff.preparing", "require_clean_head_ci"),
               ("handoff.waiting_human", "resume_handoff"),
               ("handoff.waiting_human", "refresh_planning")),
        highlighted=(("handoff.waiting_human", "refresh_planning"),),
    ),
    Item(
        "Published commits are signed by GitHub",
        "How do the commits the pipeline publishes on `riscv64-dev` and `riscv64` carry a "
        "signature, when the worker holds no key and the submission rebuilds the series under "
        "the App's identity?",
        "Every push to the fork publishes the series signed: with the one fork token of the "
        "push, each commit is created again through the Git Data API of the fork, with the "
        "tree and the message of its commit and no author or committer, so GitHub signs it "
        "under the App's identity. The signed commit is rebuilt locally from the payload and "
        "the signature GitHub returns and must hash to its SHA, and the signed head is pushed "
        "under the same exact-head lease as before. A signed commit has the trees and messages "
        "of the series and its own SHA, since GitHub dates it: the deterministic head the "
        "submission check computes still identifies the reviewed series and is checked as "
        "before, and the signed head is the head that is recorded (the pushed head of a "
        "Result, `clean_head_sha`), so the submission package names it. A branch that already "
        "holds a signed image of the series is a push that landed and is not written again. A "
        "series that cannot be signed writes nothing: a failed call, or a validation failure "
        "for a commit that is not on one parent or whose message is not UTF-8. A project that "
        "requires signed commits, such as one that runs `git verify-commit` on every commit of "
        "a pull request, accepts the upstream PR as the package opens it.",
        ("development.agent_running", "development.waiting_ci", "handoff.preparing"),
        edges=(("development.agent_running", "record_pushed_patch"),
               ("handoff.preparing", "confirm_clean_head")),
        highlighted=(("development.agent_running", "record_pushed_patch"),
                     ("handoff.preparing", "confirm_clean_head")),
    ),
    Item(
        "The upstream PR to follow is named by command",
        "How does a contribution follow a change that reaches the upstream through another "
        "pull request than the recorded one, such as one a maintainer opened and merged in "
        "place of the PR of the fork, a new PR from the same branch, or an upstream work in "
        "progress for which planning parked the request?",
        "`/upstreaming track pr=NUMBER_OR_URL` records that pull request as the upstream PR, in "
        "place of the recorded one if any. It applies in every state of `upstream_review` and "
        "of `upstream_tracking`, and in `parked.idle`, and nowhere else. The PR must be one of "
        "the upstream repository of the contribution, read in the tick and found open or "
        "merged. What follows depends on whether the pipeline can work on the PR: it writes one "
        "branch only, the upstream branch `riscv64` of the contribution fork. A PR from that "
        "branch against the base branch of the contribution takes `track_fork_pr`, when the "
        "record holds the bound upstream, the verified plan and the fork: the contribution "
        "follows it in `upstream_review.waiting_ci_or_review` as it follows the PR a human "
        "opened from the package, with its head as read, the revision bumped, and the CI "
        "evidence of the head recorded before cleared. Any other PR takes `track_upstream_pr` "
        "to `upstream_tracking.idle` and is for accounting only: the pipeline reads its state "
        "and nothing else, requests no task for it and never writes to it. Its merge is "
        "recorded as every merge is, and the release is then verified; a PR closed without a "
        "merge waits for a person, who tracks another one, resumes once it is open again, or "
        "parks. Both rules clear the requested task, the pending action and the reason of a "
        "park, and keep the generation, the fork, the plan, the pending feedback, and a pause: "
        "a parked contribution leaves the park without planning again. A tracked PR the "
        "pipeline does not write never refuses the refresh of `parked.idle`.",
        ("upstream_review.waiting_human", "parked.idle", "upstream_review.waiting_ci_or_review",
         "upstream_tracking.idle", "upstream_tracking.waiting_human", "release_wait.idle"),
        edges=(("upstream_review.waiting_human", "track_upstream_pr"),
               ("upstream_review.waiting_human", "track_fork_pr"),
               ("parked.idle", "track_upstream_pr"),
               ("parked.idle", "track_fork_pr"),
               ("upstream_tracking.idle", "track_fork_pr"),
               ("upstream_tracking.idle", "record_merge"),
               ("upstream_tracking.idle", "record_pr_closed_unmerged"),
               ("upstream_tracking.waiting_human", "resume_tracking"),
               ("upstream_tracking.waiting_human", "record_merge")),
        highlighted=(("upstream_review.waiting_human", "track_upstream_pr"),
                     ("upstream_review.waiting_human", "track_fork_pr"),
                     ("parked.idle", "track_upstream_pr"),
                     ("parked.idle", "track_fork_pr"),
                     ("upstream_tracking.idle", "track_fork_pr")),
    ),
    Item(
        "The branch identifies the upstream PR, not its head",
        "Which pull request is the one a human opened from the submission package, when its "
        "branch was updated from the base before the controller read it, or when it was merged "
        "between two ticks?",
        "The one whose head is the upstream branch `riscv64` of the contribution fork, against "
        "the base branch of the contribution, by an authorized human. Its head may be any "
        "commit, and `verify_upstream_pr` records the head it has. The open pull requests are "
        "read first; when none matches, those merged since the package was posted are, and "
        "`record_merge` follows on the next tick. One merged before the package belongs to an "
        "earlier submission from the same branch and is not read as this one. A pull request "
        "closed without a merge is no candidate, and several that match verify nothing. The "
        "PR is looked for even when the branch is missing, since a merge may delete it.",
        ("handoff.waiting_upstream_pr", "upstream_review.waiting_ci_or_review",
         "release_wait.idle"),
        edges=(("handoff.waiting_upstream_pr", "verify_upstream_pr"),
               ("upstream_review.waiting_ci_or_review", "record_merge")),
        highlighted=(("handoff.waiting_upstream_pr", "verify_upstream_pr"),),
    ),
)

OPEN_ITEMS: tuple[Item, ...] = ()
