---
title: Recovery and Retries
parent: Operations
nav_order: 4
permalink: /operations/recovery/
---

# Recovery and Retries
{: .no_toc }

The pipeline is built to continue after a failure without duplicating a remote effect and without inventing a result. This page summarizes how.

<details open markdown="block">
  <summary>Contents</summary>
  {: .text-delta }
1. TOC
{:toc}
</details>

## Continuations and fallbacks

Every terminal path of a trusted workflow explicitly continues `controller.yml`: the dispatcher, planner, and worker paths, and the `continuation` job of provisioning, development PR, publish retry, and handoff. Workflow completion events and the schedule are fallbacks if a continuation is lost. Scheduled runs can themselves be delayed or skipped, so a fallback is not a guarantee of timing.

## Failing closed

A missing task, unavailable queue state, invalid research, malformed artifacts, and exhausted dispatch retries fail closed. None of them fabricates Completion, a Result, or state.

## A dispatch that failed for the pipeline

A dispatch that never reached the queue is a failure of the dispatch path, never of the contribution. The controller does not request a task whose content it cannot commit and queue: it holds the request with an alert, charges nothing, and checks again in every tick. A contribution that waits for a human with `dispatch_failed` is resumed by the controller (`rearm_dispatch`) once the cause can have changed. That is either when the dispatcher has installed a queue Policy, preserved by the compiled one, after the failure, or when the pipeline code has changed (once per version of the code, which the next failure records). The resume gives back the budgets the lost request charged and requests the task again: no human resume is needed, and `/upstreaming resume` still works. While the installed queue Policy has a worker profile or pool that the compiled Policy drops, every dispatch is refused (`work_queue_policy_proposal_mismatch`). While a contribution holds or waits for a dispatched task and the queue is quiescent (no live Claim), the controller launches the dispatcher to reinstall the compiled Policy. It launches at most once every 30 minutes and never while a dispatcher run is in progress, so such a request waits until the queue drains.

## An interrupted planning record job

If the trusted record job of a planning run is interrupted after queue Result resolution, its partial `porting-publication` still contains the trusted task, the exact Result receipt, the plan, and the proposal. Ordinary controller collection:

1. revalidates all four;
2. requires the original planner run, attempt, and authorized artifact identity;
3. reconstructs only the missing deterministic outcome;
4. retries the idempotent exact-Result comment.

It never resets a task, fabricates a Result, or reruns the planner.

## A dispatcher that fails after an accepted dispatch

A dispatcher workflow may conclude `failure` after gh-aw reports `recovery_required`, even though the native workflow dispatch was accepted. For example, the durable ledger may record one accepted worker launch while an earlier control intent stays blocked, so safe-output processing fails closed and the worker still starts.

This is expected self-healing, not proof that nothing launched. Controller replay treats a live Claim as authoritative and neither releases nor duplicates it. Explicit continuation and the schedule fallback reconcile the terminal result.

A dispatcher run can also fail after it reserved a launch and before it started it: gh-aw creates the dispatch tag `gh-aw/work-queue/<commit>` at the commit the run pinned, and GitHub refuses that tag to the workflow token (HTTP 403) when `main` has since moved on with a change under `.github/workflows/`. The task's Work then stays claimed with its dispatch `reserved` and no worker run. Only a later queue reconciliation releases such a reservation, once the run that reserved it has ended, and every dispatcher run reconciles the queue before it dispatches. The controller reads these reservations from the replay (`queue_result.unlaunched_claims`) and, when no dispatcher run was created after the one that reserved the launch and none is in flight, launches the dispatcher free: it releases the reservation, the queue retries the task after its backoff, and the next tick launches the dispatcher again for that retry. Nothing is charged. A reservation that outlives a later dispatcher run is held with an alert.

## Several tasks at once

A dispatcher run stages every ready task, one per contribution, and launches one run for each. If the pool holds its limit of open Claims or unreleased dispatches, a task the run could not claim is not a lost dispatch: the controller reports `waiting for queue capacity` for it and charges nothing, and the task is dispatched once a Claim or a dispatch is released. When no dispatcher run ran within the last hour, the controller launches one free so that it releases the reservations of runs that ended, and a wait of 2 hours or more raises an alert. Every task that was lost is launched again by the one dispatcher launch of the tick.

## Runs that wait for a runner

The time a run waits for a hosted runner is never charged to a task. A dispatcher run that has waited 60 minutes with no job started, and a dispatcher or agent run cancelled before any job started, are failures of the pipeline: the controller holds the task, names the run in an alert, and launches the dispatcher (or reallocates a cancelled graph) free after 30 minutes, 2 hours and 8 hours, at one version of the code. After the third, the hold lasts until the code changes or a human launches the controller. A run that started a job is the task's, as before.

## Records from before the review loop

The worker reviews its own patch, so the states of the separate review (`development.review_pending`, `development.reviewing`, `development.publishing`, `handoff.review_pending` and `handoff.reviewing`) and their record fields (`held_patch`, `review_comments`, `budget.review_rejections`, `submission_review_id`) no longer exist. The record migration (`state.migrate_record_fields`, one `record_fields_migrated` event per record) removes those fields whatever they hold. It moves a record in a removed development state to `development.fix_needed` with no task and no held publication Result, so the patch is requested again. It moves a record in `handoff.review_pending` or `handoff.reviewing` to `handoff.review_due` with no rewrite, so the rewrite is made again. It turns the pending action `patch_review_unavailable` into `task_failed`. A Result of a worker run that began under the previous review contract (one that held its patch and pushed nothing, or a Result held for a publish-only retry whose report has no review loop) takes `reallocate_after_pipeline_failure`. That row allocates a fresh task graph, drops the held Result and charges nothing. See [Record schema and its migration]({{ '/state-machine/engine/' | relative_url }}#record-schema-and-its-migration).

## Refunded rejections of the changed files contradiction

The worker gate and the fork publisher once required different sets for the `changed_files` of a rewrite. Both now check the net delta from `expected_head`. A record migration (`state.migrate_rejection_refund`) refunds the `no_progress` charges of the `reject_patch_proposal` rejections that this contradiction caused and that were recorded before `engine.CONTRADICTION_CUTOFF`, provided they still count in the record's streak. When those rejections alone exhausted `no_progress` and so used the automatic refresh, it also returns that refresh. It returns a record parked for exhausted repair budgets to `development.fix_needed` with no task when its budgets remain after the refund and the invariants of that state hold. One `record_rejections_refunded` event names the refunded sequences, so no charge is refunded twice. A record that is still exhausted after the refund stays parked, and `/upstreaming refresh` restarts it. See [Record schema and its migration]({{ '/state-machine/engine/' | relative_url }}#record-schema-and-its-migration).

## Refunded retries of the planning gate failure

The research gate of the planner once took the claim's queue payload, which holds only a reference to the task file, for the task, so no plan could pass it and every planner run failed in `safe_outputs` after its agent succeeded. The gate now resolves the task from its task file in a step of its own, and a failure of that step is a failure of the pipeline (`pipeline_failure.SAFE_OUTPUTS_STEPS`), which charges nothing. A record migration (`state.migrate_plan_gate_refund`) refunds the `task_recovery` and `task_total` charges of the `allocate_task_retry` events of planning tasks recorded from the deploy of the task file reference up to `engine.PLAN_GATE_CUTOFF`, and returns a record that the exhaustion of such a task moved to a human wait to `planning.idle`, so the next tick requests a planning task without a human `resume`. One `record_plan_gate_charges_refunded` event names the refunded sequences, so no charge is refunded twice. See [Record schema and its migration]({{ '/state-machine/engine/' | relative_url }}#record-schema-and-its-migration).

## Refunded retries of the gateway's denial of queue completion

gh-aw's default `github` MCP server carried the gateway's integrity guard, which labeled a planner that read through it and then denied it its own `work_queue_claim_finish`, so the run could not finish its Claim and failed the planning gate. The agents now see no such server, and a run whose finish the gateway denies is a failure of the pipeline (`claim_finish`), which charges nothing. The dispatcher also cancels the queued Work of a removed contribution, which a dispatch had claimed ahead of a requested task. A record migration (`state.migrate_claim_denied_refund`) refunds the `dispatch_recovery`, `task_recovery` and `task_total` charges of planning and patch tasks recorded from `engine.CLAIM_DENIED_WINDOW_START` up to `engine.CLAIM_DENIED_CUTOFF`, and returns a record that the exhaustion of such a task moved to a human wait, so the next tick requests a fresh dispatch or task without a human `resume`. One `record_claim_denied_charges_refunded` event names the refunded sequences. See [Record schema and its migration]({{ '/state-machine/engine/' | relative_url }}#record-schema-and-its-migration).

## Questions of the agent that were folded as rejections

A worker that needs a decision only a human can take returns the outcome `needs_clarification` with its question. Until the row `require_clarification` existed, the pipeline folded it as `reject_patch_proposal`, which charged `no_progress` and returned to `development.fix_needed`: the human never saw the question, the repair tasks that followed could not change anything (their Results were rejected for the reproduction), and the rejections spent the budget and the automatic refresh and parked the contribution. A record migration (`state.migrate_clarification_recovery`) returns the `no_progress` charges of that streak and the automatic refresh it used, stores the question as `worker_question` evidence, and moves a record parked for exhausted repair budgets (or waiting in `upstream_review.waiting_human` for one) to the wait for the answer with the pending action `answer_question`, only for a rejection recorded before `engine.CLARIFICATION_CUTOFF`. One `record_clarification_recovered` event names the refunded sequences and carries the question; a record that waits for the answer no longer matches, so it never runs twice. The tracking issue shows the question, and the next tick takes the issue out of `Not planned`: a contribution that left `parked` for a wait of a human is set to the status of its phase, which reopens the issue, and the label `upstreaming-parked` is removed. The human answers in a comment, then posts the resume the entry names. See [Record schema and its migration]({{ '/state-machine/engine/' | relative_url }}#record-schema-and-its-migration).

## Contributions that developed on a branch of their own

While forks were shared, a contribution developed on `riscv64-<owner>-dev` with its development PR into `riscv64-<owner>-base`. Every fork now develops on `riscv64-dev` into the branch named like the upstream base. A record migration (`state.migrate_branch_names`) names `riscv64-dev` with no development PR, and the next development PR operation creates `riscv64-dev` at the recorded head (a commit of the fork, whatever the old branch holds now), opens the new PR, closes the old one with a link to it, and deletes the old branches still at the recorded head or the frozen base. No human action is needed: a task requested on the old branch is dropped (its `task_total` charge is returned) and is not requested again as such: the controller opens the development PR of the recorded head first (no task is allocated while it is due), its confirmation (`confirm_development_pr`) leads to `development.waiting_ci`, and CI on the head decides what follows: a failure returns to `development.fix_needed` with a repair task, and a pass nominates the head. A wait for the old PR's mismatch ends; a contribution that waits for a human for another reason keeps its wait, and the move happens after its resume. A branch at a commit the pipeline did not record is kept and named in the `Development PR` run's receipt (`kept_branches`): delete it by hand once nothing needs it. See [Record schema and its migration]({{ '/state-machine/engine/' | relative_url }}#record-schema-and-its-migration).

## Two contributions that share a fork network

GitHub allows one fork per fork network in an organization, and the fork's name derives from the repository name only. When a second contribution targets a repository of a network that already has a fork in `riseproject-upstreaming` (for example `example-org/widget` and `sample-dev/widget`, whose fork `riseproject-upstreaming/widget` belongs to the first), the `Fork Provisioning` run fails in `provisioning.check_fork`. The contribution waits for a human in `provisioning.waiting_human` with `provisioning_operation_failed`, and the pipeline never reuses, renames, deletes, or replaces the fork. The status entry on the tracking issue names the fork, its parent, its network root, and the contribution that uses it. The same wait is entered when the repository at the fork's name is not a fork, is a fork of an unrelated network, is archived, or has another repository ID than the recorded one.

To recover:

1. Read the status entry (or the `Fork Provisioning <operation id>` run) to see which contribution holds the fork.
2. Decide which contribution keeps it. If the other contribution still needs the fork, post `/upstreaming park` on the waiting one, or leave it waiting.
3. If the other contribution is done with the fork, have an organization owner of `riseproject-upstreaming` delete or rename it (for a repository that is not a fork or an unrelated fork, the same; for an archived fork, unarchive it).
4. Post `/upstreaming resume` on the waiting contribution. Provisioning then runs again and creates the fork, or adopts the one that is now free.

See [Remote operations]({{ '/state-machine/engine/' | relative_url }}#remote-operations) for the receipt.

## A tracking issue that was deleted

When the owner deletes a tracking issue, GitHub answers 410 ("This issue was deleted") or 404 on every read of it. The collector reads the issue directly before it reads anything else of it; a 404 or 410 there, or on its comments confirmed by a direct read, marks the issue as deleted, and the contribution takes `withdraw_deleted_issue` from whatever state it is in (`closed.idle`, `terminal_reason` `withdrawn`). The rest of the tick is not affected. A 404 on the comments while the issue is still readable withdraws nothing and fails as before. Nothing is written to the deleted issue: no ledger comment, no command feedback, no status, no label. The fork, the `riscv64-dev` branch, and the development PR stay as they are, and a person removes them if they are not wanted. A human who deleted the issue by mistake cannot bring the contribution back: a new request is filed.

## Repairing tracking-issue output

Human-facing ledger entries, failure replies, and terminal reactions scan durable state and hidden markers. A failure after the state commit is repaired by a later tick without duplicate comments.

## A receipt the run listing lagged on

When the controller collected from a lagging filtered run listing, a run that had uploaded its receipt was missing from it, and the controller launched the same provisioning operation again, which charged `operation_launch`. The collectors now find receipts through the artifact index (see [How the controller finds receipts]({{ '/operations/workflows/' | relative_url }}#how-the-controller-finds-receipts)), so this no longer happens. The one such launch on the record was not refunded and no migration repairs it: the charge counts on the operation, not on a budget of the record, the operation was confirmed by the receipt of the first run, and the record has moved on. A record in that position needs nothing from a person.

## Where the details are

- [State Publication]({{ '/security/state-publication/' | relative_url }}) covers retries when `main` moves.
- [Errors while a tick runs]({{ '/state-machine/engine/' | relative_url }}#errors-while-a-tick-runs) covers how an error in one contribution pauses only that contribution.
- [Remote operations]({{ '/state-machine/engine/' | relative_url }}#remote-operations) covers operation receipts, discovery, and resolving an operation by hand.

A development PR run that creates `riscv64-dev` at a head that changes `.github/workflows/*` needs the fork token's `workflows: write`; without it the ref creation fails with HTTP 403 and the launch is charged to `operation_launch`. The launches of `op-a38cc0ed02bfbb73bb1afbb3`, which failed that way, are returned once (`launch_refunded`).
