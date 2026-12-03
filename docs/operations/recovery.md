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

Every terminal path of a trusted workflow explicitly continues `controller.yml`: the planner and worker paths. Fork provisioning and every other remote effect of the controller run inside the controller itself, and a state commit of the controller starts a follow-up controller run. Workflow completion events and the schedule are fallbacks if a continuation is lost. Scheduled runs can themselves be delayed or skipped, so a fallback is not a guarantee of timing.

## Failing closed

A missing or refused task file, a run that cannot be listed, invalid research, malformed artifacts, and exhausted task retries fail closed. None of them fabricates a Result or state.

## A launch that never shows a run

The controller launches each planner or worker run after the state commit that records the launch (`active_task.launched_at`), and finds the run by its name, the task id, in the listing of the newest runs. A launch that fails, or a run that GitHub dropped, leaves a launched task with no run of its name. After `lifecycle.TASK_RUN_START_MINUTES` (30) minutes from the launch, the controller treats the task as one whose run never started and recovers it like a run that ended without a usable Result (`task_recovery` in the report): `allocate_task_retry` allocates a fresh task at the next revision with a new task id and counts the failure in `failed_tasks` and the fresh task in `task_total`, and once one of them is spent `exhaust_failed_tasks` waits for a human with the pending action `task_failed`, which names the spent counter (`task_total` first). A task id that already has a run is never launched again. A requested task that was not launched and whose id already names a run is recovered the same way by the next tick, so it never waits for a launch that cannot come.

## A run that ended without a usable Result

A completed planner or worker run whose Result the controller cannot use ends its task in the same way: a run with no unexpired `porting-publication` artifact, an artifact not collected within 60 minutes of the run ending, or a collected Result that left the task requested. A run that has not completed is waited for.

## An interrupted planning record job

If the trusted record job of a planning run is interrupted after it resolved the run's Result (`run_result`), its partial `porting-publication` still contains the trusted task, the exact Result receipt, the plan, and the proposal. Ordinary controller collection:

1. revalidates all four;
2. requires the original planner run, attempt, and authorized artifact identity;
3. reconstructs only the missing deterministic outcome;
4. retries the idempotent exact-Result comment.

It never resets a task, fabricates a Result, or reruns the planner.

## Several tasks at once

The controller launches one run per task, one task per contribution, with at most `concurrency.coding_workers` (16) planner and worker runs in flight: the runs listed as not completed and the launched tasks whose run is not listed yet. A task over the cap is not lost: the report names it under `task_launch_deferred`, nothing is charged, and a later tick launches it once a run completes, oldest request first. The launch of one task that fails does not stop the launches of the others. Without the listing of runs nothing is launched in that tick.

## Runs that wait for a runner

The time a run waits for a hosted runner is never charged to a task: a planner or worker run that has not completed is waited for. A run that ended without starting any job, and a run that failed before its agent for a failure of the pipeline, are failures of the pipeline: the controller holds the task, names the run in an alert, and relaunches it free (`reallocate_after_pipeline_failure`, which charges nothing) after 30 minutes, 2 hours and 8 hours, at one version of the code, or as soon as the code changes or a human launches the controller. After the third, the hold lasts until the code changes or a human launches the controller. A run that started a job and failed in a step of the contribution is the task's.

## The four retry counters

A contribution counts its retries in four counters, each with a limit in `policy.json`. When one reaches its limit, the contribution waits for a human, and `pending_human_action.counter` of the record names the counter. `/upstreaming resume` starts again exactly the counter the wait names, and no other.

| Counter | What it counts | Limit | When it starts again |
| --- | --- | --- | --- |
| `task_total` | Every task allocated for the contribution, of any kind (`budget.attempts_used`). | `retries.max_tasks_per_contribution`: 36 | With a new generation of the contribution, and on the resume of a wait that names it. |
| `failed_tasks` | The agent tasks in a row that did not end in a head whose tests pass, or in an accepted plan or submission rewrite (`budget.failed_tasks`): a rejected plan, proposal or rewrite, a pushed head whose tests are not known to pass yet, a rerun the worker asked for, a run that ended or never started without a usable Result. A failure of the pipeline before the agent starts is not counted, and neither is a task that ends with a question for a human or whose branch moved under it. | `retries.failed_tasks`: 3 | When tests pass on a head, when an actionable review is recorded while CI is awaited and no failure is recorded for the head, when a plan or a submission rewrite is accepted, on `/upstreaming refresh`, and on the resume of a wait that names it. A pushed patch whose tests fail does not start it again: the repair that follows adds to the count. |
| `test_reruns` | The reruns of CI jobs on one exact head, for any reason (`budget.reruns.count` for `budget.reruns.head_sha`): the failed jobs a repair worker asks to rerun, and the jobs that were cancelled or lost their runner, which the controller reruns. There is one count per head, not one per job or per reason. | `retries.test_reruns`: 2 | Whenever the recorded head changes, and on the resume of a wait that names it. |
| `github_failures` | The failed GitHub calls and reads in a row of the step the contribution is in (`budget.github_failures.count`): a pass of the controller in which a call of an effect it makes itself failed or was not read back (the fork and its development branch, the development PR, the upstream branch, the submission package), and a failed read of the upstream repository or base branch without a definitive answer. Failed reads are counted at most once per slot of `retries.source_unavailable_minutes` (60) divided by the limit, so 20 minutes. | `retries.github_failures`: 3 | On the first success: the row that confirms the effect, a tick that reads the upstream while only failed reads are counted, and the resume of a wait that names it. |

A failed call exhausts `github_failures` by the count alone. A failed read exhausts it only once `retries.source_unavailable_minutes` (60) minutes have passed since the first counted failure and the count is reached.

What the wait is called depends on the counter and on where the contribution is:

- `task_total` (`exhaust_task_total`): `task_budget_exhausted`, when a task is due and none is left. A run that ended, or never started, without a usable Result when none is left waits with `task_failed` instead (`exhaust_failed_tasks`), and the wait still names `task_total`.
- `failed_tasks` (`exhaust_failed_tasks`): `planning_failed` when a planning task is due, `repair_budget_exhausted` when a repair is due in development or upstream review, and `task_failed` when a submission rewrite is due or when a run ended, or never started, without a usable Result.
- `test_reruns` (`exhaust_test_reruns`): `ci_interrupted`, when a required job is interrupted again after the reruns of the head are spent. A repair worker that asks for a rerun when none is left has its proposal rejected instead (`reject_patch_proposal`).
- `github_failures` (`exhaust_github_failures`): the action names the step that failed, `provisioning_exhausted`, `development_pr_not_opened`, `upstream_branch_failed` or `submission_comment_failed` for a call, and `base_branch_unavailable` or `upstream_unavailable` for reads of the upstream.

The rules are in the [Transition Engine]({{ '/state-machine/engine/' | relative_url }}#task-identity-and-budgets).

## An exhausted repair budget

The pipeline never makes a new plan on its own. When the tasks in a row that did not end in a head whose tests pass (`failed_tasks`) reach their limit in development, the contribution waits in `development.waiting_human` with the pending action `repair_budget_exhausted`, and the tracking issue says so. A human then does one of these:

- comments on the tracking issue with what to try next and posts `/upstreaming resume`: the counter that ran out starts again, and the next task carries the comment, with every earlier plan, report, patch and CI log, in its history;
- posts `/upstreaming refresh`: complete planning runs again on the existing fork, and the planner carries the same history;
- posts `/upstreaming park` to stop.

A resume, however long the stop lasted, never runs planning again.

## Records from before planning ran again only by command

The pipeline once ran planning again on its own: once per generation when a repair budget ran out (`refresh_on_exhaustion`, then a park), and on a resume after a stop of more than seven days (`resume_stale`). Neither row exists. The record migration (`state.migrate_record_fields`, one `record_fields_migrated` event) removes the field that counted the first, `automatic_refresh_used`, whatever its value. A planning that one of those rows had already recorded when they were removed (a record in `queued.idle` or `planning` that names its `refresh`) runs to its end, since the plan it replaces is already cleared: its Result returns to development through `readmit_development`. A contribution those rows parked stays parked until `/upstreaming refresh`. The events of those rows stay in the ledger under their names.

## Records from before the review loop

The worker reviews its own patch, so the states of the separate review (`development.review_pending`, `development.reviewing`, `development.publishing`, `handoff.review_pending` and `handoff.reviewing`) and their record fields (`held_patch`, `review_comments`, `budget.review_rejections`, `submission_review_id`) no longer exist. The record migration (`state.migrate_record_fields`, one `record_fields_migrated` event per record) removes those fields whatever they hold. It moves a record in a removed development state to `development.fix_needed` with no task, so the patch is requested again. It moves a record in `handoff.review_pending` or `handoff.reviewing` to `handoff.preparing` with no task and no rewrite, so the rewrite is made again. It turns the pending action `patch_review_unavailable` into `task_failed`. A Result of a worker run that began under the previous review contract (status `verified`, one that held its patch and pushed nothing, or `unreviewed`) is a failure of the pipeline that takes `reallocate_after_pipeline_failure`, a fresh task that charges nothing, at most 3 times before each charged retry. See [Record schema and its migration]({{ '/state-machine/engine/' | relative_url }}#record-schema-and-its-migration).

## Records from before the push of the worker run

A worker run pushes its own commits, so the separate publication of a patch (a trusted job that rebuilt the series from the mbox and pushed it as a branch operation, and the Publish Retry workflow that retried it) no longer exists, and neither do its record fields (`proposal_artifact`, `publication_operation_id`, `pending_publication`), the `publish_recovery` budget, or the pending action `publication_infrastructure_failure`. The record migration (`engine.with_defaults`, run by the controller with its `record_fields_migrated` event) removes those fields whatever they hold, renames the replay fence `processed_publications` to `processed_results`, and turns `publication_infrastructure_failure` into `task_failed`. A record that held a pending publication in `development.agent_running` or `upstream_review.agent_running` with no task is moved to `development.fix_needed` or `upstream_review.fix_needed`, so a fresh task is requested; no record held one when the change was made. The files under `.state/operations/` stay as history: nothing reads or writes them. An outcome of an earlier pipeline is still folded: `published` as a pushed Result whose checks passed, `uncertain` and `infra_error` as a task without a usable Result.

## Refunded rejections of the changed files contradiction

The worker gate and the fork publisher of an earlier pipeline once required different sets for the `changed_files` of a rewrite. The worker gate and the check after the push now both read the net delta from `expected_head`. A record migration (`state.migrate_rejection_refund`) refunds the `failed_tasks` charges of the `reject_patch_proposal` rejections that this contradiction caused and that were recorded before `engine.CONTRADICTION_CUTOFF`, provided they still count in the record's streak. It returns a record parked for exhausted repair budgets to `development.fix_needed` with no task when its budgets remain after the refund and the invariants of that state hold. One `record_rejections_refunded` event names the refunded sequences, so no charge is refunded twice. A record that is still exhausted after the refund stays parked, and `/upstreaming refresh` restarts it. See [Record schema and its migration]({{ '/state-machine/engine/' | relative_url }}#record-schema-and-its-migration).

## Refunded retries of the planning gate failure

The research gate of the planner once took the payload its run was given, which holds only a reference to the task file, for the task, so no plan could pass it and every planner run failed in `safe_outputs` after its agent succeeded. The gate now resolves the task from its task file in a step of its own, and a failure of that step is a failure of the pipeline (`pipeline_failure.SAFE_OUTPUTS_STEPS`), which charges nothing. A record migration (`state.migrate_plan_gate_refund`) returns the `failed_tasks` and `task_total` counted by the `allocate_task_retry` events of planning tasks recorded from the deploy of the task file reference up to `engine.PLAN_GATE_CUTOFF`, and returns a record that the exhaustion of such a task moved to a human wait to `planning.idle`, so the next tick requests a planning task without a human `resume`. One `record_plan_gate_charges_refunded` event names the refunded sequences, so no charge is refunded twice. See [Record schema and its migration]({{ '/state-machine/engine/' | relative_url }}#record-schema-and-its-migration).

## Questions of the agent that were folded as rejections

A worker that needs a decision only a human can take returns the outcome `needs_clarification` with its question. Until the row `require_clarification` existed, the pipeline folded it as `reject_patch_proposal`, which charged `failed_tasks` and returned to `development.fix_needed`: the human never saw the question, the repair tasks that followed could not change anything (their Results were rejected for the reproduction), and the rejections spent the budget and parked the contribution, after the pipeline of that time had run planning again once on its own. A record migration (`state.migrate_clarification_recovery`) returns the `failed_tasks` charges of that streak, stores the question as `worker_question` evidence, and moves a record parked for exhausted repair budgets (or waiting in `development.waiting_human` or `upstream_review.waiting_human` for one) to the wait for the answer with the pending action `answer_question`, only for a rejection recorded before `engine.CLARIFICATION_CUTOFF`. One `record_clarification_recovered` event names the refunded sequences and carries the question; a record that waits for the answer no longer matches, so it never runs twice. The tracking issue shows the question, and the next tick takes the issue out of `Not planned`: a contribution that left `parked` for a wait of a human is set to the status of its phase, which reopens the issue, and the label `upstreaming-parked` is removed. The human answers in a comment, then posts the resume the entry names. See [Record schema and its migration]({{ '/state-machine/engine/' | relative_url }}#record-schema-and-its-migration).

## Contributions that developed on a branch of their own

While forks were shared, a contribution developed on `riscv64-<owner>-dev` with its development PR into `riscv64-<owner>-base`. Every fork now develops on `riscv64-dev` into the branch named like the upstream base. A record migration (`state.migrate_branch_names`) names `riscv64-dev` with no development PR, and the controller, when it next opens the development PR, creates `riscv64-dev` at the recorded head (a commit of the fork, whatever the old branch holds now), opens the new PR, closes the old one with a link to it, and deletes the old branches still at the recorded head or the frozen base. No human action is needed: a task requested on the old branch is dropped (its `task_total` charge is returned) and is not requested again as such: the controller opens the development PR of the recorded head first (no task is allocated while it is due), its read-back (`open_development_pr`) leads to `development.waiting_ci`, and CI on the head decides what follows: a failure returns to `development.fix_needed` with a repair task, and a pass nominates the head. A wait for the old PR's mismatch ends; a contribution that waits for a human for another reason keeps its wait, and the move happens after its resume. A branch at a commit the pipeline did not record is kept and named in the `open_development_pr` event (`kept_branches`): delete it by hand once nothing needs it. See [Record schema and its migration]({{ '/state-machine/engine/' | relative_url }}#record-schema-and-its-migration).

## A remote effect of the controller that fails

The controller opens the development PR of a pushed head, starts or reruns CI on a head, writes the upstream branch, and posts the submission package itself, in the effects pass of its own run. Each effect reads first, writes only what is absent, and reads back, and its lifecycle row is taken only on a read-back that matches. A call that fails, or whose answer is lost, takes no row and needs nothing from a person: the next controller run starts again from the read, so a PR, a branch, or a comment that an unclear call did create is found and recorded, never created twice.

A pass in which a call of the development PR, the upstream branch, or the submission package failed is counted in `github_failures`. After `retries.github_failures` (3) such passes in a row the contribution waits for a human: in `development.waiting_human` with `development_pr_not_opened`, or in `handoff.waiting_human` with `upstream_branch_failed` or `submission_comment_failed`. To recover, read the `effects` list of the report in the step summary of the failed `Controller` runs (each entry names the contribution, the effect, its status and a bounded reason), correct the cause, then post `/upstreaming resume`: the counter starts again and the next run makes the effect again.

Some outcomes are decided at once, without a count: a reviewed series that does not rebuild, or an upstream branch that moved under the lease or before the package is posted, returns the contribution to development (`return_for_repair`); a pull request open from the upstream branch, or a missing development branch, waits in `handoff.waiting_human` with `upstream_branch_blocked` until a human closes the pull request or restores the branch and resumes. A rerun of interrupted CI that could not be requested is asked for again by the next observation, within `test_reruns`, and is not counted in `github_failures`. See [Remote effects]({{ '/state-machine/engine/' | relative_url }}#remote-effects).

## A submission that waits for a human

Everything automatic between `/upstreaming submit-upstream` and the submission package happens in `handoff.preparing`: the rewrite task, the upstream branch, the tests on the clean head, and the package comment. The status page shows which of the four steps is in progress (`step N of 4`). A step that fails repeatedly or needs a person leads to `handoff.waiting_human`, and the pending action names the cause: `task_failed` or `task_budget_exhausted` for the rewrite task, `base_branch_unavailable` or `upstream_unavailable` when the upstream could not be read for it, `upstream_branch_failed` or `upstream_branch_blocked` for the upstream branch, `ci_interrupted` or `clean_head_ci_missing` for the tests, `submission_comment_failed` for the package. Correct the cause, then post `/upstreaming resume` with the revision the tracking issue shows. The one resume (`resume_handoff`) returns to `handoff.preparing` whatever the pending action, and the controller does again the first step that is not done: what the record already holds (the accepted rewrite, the clean head, the passing tests of that head) is kept and not done again. An accepted rewrite whose artifact expired during the wait is cleared, and a fresh rewrite is requested.

## Records from before the submission was prepared in one state

The steps of the submission were once states of their own: `handoff.review_due`, `handoff.agent_running`, `handoff.building_upstream_branch`, `handoff.waiting_ci` and `handoff.preparing_submission`. A one-shot migration (`migrations/merge_handoff_states.py`, run once by the migration job and removed in the commit that publishes what it wrote, with one `record_fields_migrated` event per record) moves a record in one of them to `handoff.preparing` and changes no other field: the requested task, the accepted rewrite and the clean head the record holds name the step that is due. A record that was in `handoff.preparing_submission` holds no evidence of the tests of its clean head (`clean_head_ci_evidence_id`), so the next observation reads those tests again and records them before the package is posted. No human action is needed. The events of those states, and of the resumes `resume_submission_review`, `resume_upstream_branch`, `resume_submission_preparation` and the `resume_ci` of the handoff wait, stay in the ledger under their names and are read as `handoff.preparing` and `resume_handoff`.

## Records from before the controller made its remote effects

A record written while separate workflows made the remote effects can name an open operation and a counter of its launches. The record migration (`engine.with_defaults`, with its `record_fields_migrated` event) removes `active_operation_id` whatever it holds, turns a counter `operation_launch`, `upstream_branch` or `submission_comment` that a wait names into `github_failures`, and the pending action `development_pr_launch_exhausted` into `development_pr_not_opened`. No human action is needed: the next effects pass reads what exists and continues from it. The files under `.state/operations/` stay as history.

## A fork that could not be provisioned

The controller creates the fork and the development branch of a request before its planning. A temporary failure (a failed read, a write GitHub did not confirm) is tried again by a later controller run and needs nothing from a person; after `retries.github_failures` (3) of them in a row (`github_failures`) the request waits in `queued.waiting_human` with `provisioning_exhausted`. A definite failure (the fork's name is taken, another contribution develops on the fork's development branch, a setting or a workflow cannot be set, a write is refused) waits at once with `provisioning_failed`. No planning starts while the request waits.

To recover, read the status entry and the `Controller` run it points to, correct the cause (for a refused write, the installation and the permissions of the forks' organization App), then post `/upstreaming resume`: the request returns to `queued.idle` and the next controller runs provision again, reusing whatever an earlier pass created. A `riscv64-dev` that an earlier generation of the request, or an earlier request for the same upstream, left on the fork is no failure: the pass moves it to the bound base commit, and the `provision_fork` event names the head it had (`replaced_head`), which the events of that earlier generation record too. `/upstreaming park` stops instead. A fork created for a request that is later parked, closed, or withdrawn is left in the organization.

A token of the forks' organization App that cannot be minted for provisioning is not such a failure. Each token is minted once, and a failed mint of the provisioning pass fails the `Controller` run at its reconcile step, which mints them itself, with an `App token` error annotation: the run reconciles nothing, for any contribution, and the workflow token is never used instead. The records stay where they are, nothing is charged, and every later run mints again, so the controller stays failed until the mint works. Correct the installation and the permissions of the App; nothing is posted on the issue, and no resume is needed.

A fork token that cannot be minted for any other effect (the development PR, a CI start or rerun, the upstream branch) fails that effect only: the run shows an `App token` error annotation, reconciles every other contribution, and folds the failure like any failed GitHub call of the effect, so a mint that keeps failing ends in the human wait of that effect. Correct the installation and the permissions of the App on that fork, then `/upstreaming resume` if the contribution already waits.

## Two contributions that share a fork network

GitHub allows one fork per fork network in an organization, and the fork's name derives from the repository name only. When a second contribution targets a repository of a network that already has a fork in `riseproject-upstreaming` (for example `example-org/widget` and `sample-dev/widget`, whose fork `riseproject-upstreaming/widget` belongs to the first), the provisioning pass of the `Controller` run fails in `provisioning.check_fork`. The contribution waits for a human in `queued.waiting_human` with `provisioning_failed`, and the pipeline never reuses, renames, deletes, or replaces the fork. The status entry on the tracking issue names the fork, its parent, its network root, and the contribution that uses it. The same wait is entered when the repository at the fork's name is not a fork, is a fork of an unrelated network, is archived, or has another repository ID than the recorded one.

To recover:

1. Read the status entry (or the log of the `Controller` run that provisioned) to see which contribution holds the fork.
2. Decide which contribution keeps it. If the other contribution still needs the fork, post `/upstreaming park` on the waiting one, or leave it waiting.
3. If the other contribution is done with the fork, have an organization owner of `riseproject-upstreaming` delete or rename it (for a repository that is not a fork or an unrelated fork, the same; for an archived fork, unarchive it).
4. Post `/upstreaming resume` on the waiting contribution. The controller then provisions again and creates the fork, or adopts the one that is now free.

See [Fork provisioning]({{ '/state-machine/engine/' | relative_url }}#fork-provisioning) for the outcome and the clash cases.

## A tracking issue that was deleted

When the owner deletes a tracking issue, GitHub answers 410 ("This issue was deleted") or 404 on every read of it. The collector reads the issue directly before it reads anything else of it; a 404 or 410 there, or on its comments confirmed by a direct read, marks the issue as deleted, and the contribution takes `withdraw_deleted_issue` from whatever state it is in (`closed.idle`, `terminal_reason` `withdrawn`). The rest of the tick is not affected. A 404 on the comments while the issue is still readable withdraws nothing and fails as before. Nothing is written to the deleted issue: no ledger comment, no command feedback, no status, no label. The fork, the `riscv64-dev` branch, and the development PR stay as they are, and a person removes them if they are not wanted. A human who deleted the issue by mistake cannot bring the contribution back: a new request is filed.

## Repairing tracking-issue output

Human-facing ledger entries, failure replies, and terminal reactions scan durable state and hidden markers. A failure after the state commit is repaired by a later tick without duplicate comments.

## Where the details are

- [State Publication]({{ '/security/state-publication/' | relative_url }}) covers retries when `main` moves.
- [Errors while a tick runs]({{ '/state-machine/engine/' | relative_url }}#errors-while-a-tick-runs) covers how an error in one contribution pauses only that contribution.
- [Remote effects]({{ '/state-machine/engine/' | relative_url }}#remote-effects) covers the effects the controller makes itself, their read-back, and the `github_failures` counter.

Creating `riscv64-dev` at a head that changes `.github/workflows/*` needs the fork token's `workflows: write`; without it the ref creation fails with HTTP 403, and the pass is counted in `github_failures` like any failed call.
