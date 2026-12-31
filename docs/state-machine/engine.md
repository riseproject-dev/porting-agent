---
title: Transition Engine
parent: State Machine
nav_order: 3
permalink: /state-machine/engine/
---

# Transition Engine
{: .no_toc }

The [Lifecycle Table]({{ '/state-machine/table/' | relative_url }}) is the contract. `pipeline/engine.py` is the sole write path for lifecycle state, pause state, revision, generation, requested tasks, and other table-owned fields. Use the table for row-level guards and effects; use this page to operate the engine.

## Taking a transition

Call `engine.try_apply_transition(record, verb, ...)` with the facts and values the row requires. It is pure: `Applied` returns the changed record and event, while `Refused` leaves the record unchanged. Unknown verbs, contradictory facts, and values not set by the row are programming errors. Callers must dispatch every refusal through `engine.HANDLING`; only `pipeline/engine.py` may apply table effects.

## What the pipeline takes through the engine

`engine.PIPELINE_VERBS` is the executable inventory and `engine.UNWIRED_VERBS` must be empty unless a Known Gaps entry names the blocking decision. The pipeline currently takes:

`nominate_for_handoff`, `return_for_repair`, `record_actionable_review`, `record_explanation`, `record_head_change`, `record_ci_failure`, `record_ci_cancelled`, `return_for_feedback`, `record_pr_mismatch`, `rerun_interrupted_ci`, `exhaust_test_reruns`, `require_head_ci`, `record_pushed_patch`, `reject_pushed_patch`, `reject_patch_proposal`, `discard_stale_patch`, `request_ci_rerun`, `answer_feedback`, `exhaust_failed_tasks`, `record_late_effect`, `begin_provisioning`, `dispatch_planning`, `request_patch`, `request_repair`, `request_upstream_revision`, `request_review_revision`, `exhaust_task_total`, `allocate_task_retry`, `reallocate_after_pipeline_failure`, `reject_plan`, `admit_development`, `park_planning`, `close_planning`, `submit_upstream`, `retract_submission`, `abandon`, `pause`, `resume_pause`, `park_contribution`, `refresh_planning`, `restart_generation`, `pause_on_identity_change`, `resume_planning`, `resume_provisioning`, `resume_ci`, `resume_development`, `resume_handoff`, `resume_upstream_review`, `resume_upstream_revision`, `resume_release_observation`, `track_upstream_pr`, `track_fork_pr`, `resume_tracking`, `record_reminder`, `pause_on_processing_error`, `withdraw_request`, `withdraw_deleted_issue`, `record_source_unavailable`, `require_base_branch`, `exhaust_github_failures`, `follow_renamed_base`, `resume_renamed_base`, `resume_upstream_read`, `provision_fork`, `record_provisioning_failure`, `require_provisioning_intervention`, `open_development_pr`, `request_submission_rewrite`, `accept_submission_rewrite`, `reject_submission_rewrite`, `expire_submission_rewrite`, `confirm_clean_head`, `require_branch_intervention`, `confirm_submission_package`, `accept_clean_head_ci`, `require_clean_head_ci`, `verify_upstream_pr`, `record_audit_observation`, `record_upstream_ci_failure`, `record_upstream_ci_pass`, `record_merge`, `record_pr_closed_unmerged`, `record_pushed_revision`, `reject_pushed_revision`, `replan_revision`, `require_reviewer_answer`, `require_clarification`, `record_release_incomplete`, `require_release_intervention`, and `verify_release`.

## Task identity and budgets

A Result folds only when its requested task, generation, revision, and phase match the record. Other Results take `record_late_effect`. Allocation and recovery rows charge the table budgets; exhaustion takes its named human-wait row, and the matching resume restarts only the counter in `pending_human_action.counter`.

### The upstream base branch

Before work is allocated, the controller binds the upstream repository, base ref, and base SHA. A missing or unreadable base waits for a human or retries within `github_failures` as the table says; an upstream-review PR can follow a verified base-branch rename.

## Development

Development runs only from `development.fix_needed`. A task produces a reviewed pushed head, the controller opens or adopts its development PR, and CI plus actionable feedback decide whether to repair, wait, or nominate the exact head for handoff. A changed head is recorded before new work is requested.

### What the worker run pushes

The worker push is accepted only after trusted checks and a branch read-back. A rejected or stale push returns to repair; an unmatched or delayed Result is late or retried according to the table. The worker never creates the fork, development PR, upstream branch, or submission package.

## The review loop

Workers review their own proposed patch or rewrite in bounded rounds. Trusted checks require the recorded loop shape and reject a pushed patch or rewrite that leaves a P0 finding open.

## What CI requires

CI is evaluated on the exact recorded head. Required jobs must execute and pass; skipped, neutral, stale, and publication jobs do not establish a pass. A blocking failure or actionable feedback requests repair, while a complete but verdict-less head waits for human action.

## Cancelled jobs

A cancellation caused by matrix fail-fast or concurrency is no verdict. Other cancelled required jobs are repair failures; jobs that lost their runner use the bounded rerun path.

## CI reruns

`rerun_interrupted_ci` records interrupted runs and the controller requests their rerun as a remote effect. `test_reruns` is per head; exhaustion waits for a human, and a successful resume observes the head again.

## Upstream review and release

After a human opens the upstream PR from the package, observation verifies one matching PR, tracks its CI and review, and requests revisions when required. A merge enters release observation, which verifies the release evidence required by the table or waits for an operator.

### A tracked upstream PR

`/upstreaming track pr=NUMBER_OR_URL [revision=N] [reason="..."]` names the pull request the contribution follows, in place of the recorded one if any. Use it when the change reaches the upstream another way: a pull request a maintainer opened and merged instead of the one from the fork, a new pull request opened from the same branch, or an upstream work in progress for which planning parked the request. The command applies in every state of `upstream_review` and of `upstream_tracking`, and in `parked.idle`, and nowhere else. It clears the requested task, the pending action, and the reason of a park, and keeps the generation, the pending feedback, and a pause; from `parked.idle` no planning runs.

The controller reads the named pull request before commands are applied (`collect.tracked_pulls`). The command is refused, with the reason in its reply, unless the pull request belongs to the upstream repository of the contribution and is open or merged.

What follows depends on whether the pipeline can write the pull request (`decide.tracked_pull_on_fork`). It writes one branch only, `riscv64` of the contribution fork.

- A pull request from that branch, against the base branch of the contribution, takes `track_fork_pr`, when the record holds the bound upstream, the verified plan, and the fork; a record parked before development does not, and its pull request is tracked for accounting only. The contribution follows it in `upstream_review.waiting_ci_or_review` as it follows the pull request a human opened from the package: its CI, reviews, head, merge, and closure are observed, and revision tasks answer them. The head is recorded as read, the revision is bumped, and the CI evidence of the head recorded before is cleared.
- Any other pull request takes `track_upstream_pr` to `upstream_tracking.idle`, and is for accounting only. Observation reads its state and nothing else (`observe_ci._observe_tracked_pr`): no task is requested for it, its reviews, CI, and head are not followed, and nothing is written to it. A merge takes `record_merge` and release observation follows as for every merge, on the tick after the command when the pull request is already merged. A pull request closed without a merge takes `record_pr_closed_unmerged` and waits in `upstream_tracking.waiting_human`: track another pull request, `resume` once it is open again (`resume_tracking`), or `park`.

Tracking again replaces the pull request, and tracking the pull request of the fork from `upstream_tracking` or `parked.idle` returns the contribution to upstream review. A tracked pull request that stays in the record after a park never refuses the `refresh` of `parked.idle`, where an open pull request from `riscv64` of the fork does.

### HTTP cache

The controller cache is an optimization for GitHub reads, not a source of lifecycle truth. A cache failure must not create a transition; each remote effect still requires its read-back.

No stored answer is used without asking the server. Every read for which an answer is stored is a conditional request, and the stored body is used only when the reply is `304 Not Modified`, which does not count against the GitHub rate limit. The controller workflow keeps the cache file from one tick to the next.

GitHub's ETag depends on the token, not only on the answer. It is the SHA-256 of the `Accept` and `Authorization` headers of the request, each followed by a colon, and of the uncompressed body (`collect.github_etag`); a compressed answer carries the same value after `W/`. GitHub does not document this. Every run has an App installation token of its own, so the ETag one run stored never matches in the next. A conditional read of the GitHub API therefore sends two ETags in `If-None-Match` (`collect._GitHubAdapter`): the stored one, and the one computed from the stored body with the token of the request. GitHub replies `304` when either matches. If GitHub computes an ETag another way, neither matches and it sends the whole answer: the failure is a full read, never a stale answer.

GitHub also says that its answers vary with `Authorization`. The token is never stored, so the cache could not match a stored answer on it; the name is removed from the `Vary` header of an answer before it is stored. This is safe because every stored answer is revalidated with the token of the request.

What keeps the reads revalidated:

- Every read of the GitHub API sends the same `Accept` header, which is part of the hash.
- A read uses the same URL and parameters on every tick. Another page size or filter is another entry, with another ETag.
- The pages of a list are the ones the `Link` header names, so each page is an entry of its own.
- `If-Modified-Since` is sent as well when the stored answer has a `Last-Modified` date. GitHub decides by the ETag when it gets both.

The repository-level list of workflow runs (`actions/runs?head_sha=...`) has an ETag that is not the computed one, for a reason that is not known. A run with another token reads it in full.

An entry no read asked for in seven days is dropped when the file is opened, and a file above its size bound loses first the entries asked for longest ago. A `304` renews the date an entry was last asked for.

To check the cache, read the log of a tick run with `--verbose`. It has one line per read with the status of the reply and the validator sent, and one more line for each full answer of GitHub whose ETag is not the computed one. The last line of the tick gives the totals, which the report also holds under `http_cache`: `requests`, `revalidated` (the `304` replies) and `other_etag`.

## The plan decides

A verified plan admits development, parks, or closes a contribution. A rejected or unusable plan is retried within its budget; only `/upstreaming refresh` starts a new planning generation.

## When a tick runs

A tick has three steps (`tick._run`):

1. Load the policy and the committed state.
2. Tick every tracking issue: the issues that carry the `upstreaming-request` label, and the issues that track a contribution. A thread pool runs `tick.tick_issue` for each, sixteen at a time. The Controller runs the tick on a free-threaded build of Python (`UV_PYTHON: 3.14t`), so the threads run in parallel. Each session keeps one connection per thread to a host (`collect.READ_THREADS`).
3. Commit the files of `.state/` that changed, and push them. This step knows nothing of the issues.

## One tracking issue at a time

The tick first reads whether the issue is [archived on the project](#archived-issues), and does nothing else for one that is.

One thread does everything for one tracking issue, in this order, and nothing passes from one issue to another. Intake and provisioning read the records of the other contributions as they were committed.

1. **Read.** Everything the issue needs is read from GitHub: the issue and its comments, the runs and Results of its tasks, the branch, the CI, the pull requests, and its item on the organization project (`tick.read_issue`).
2. **Project** the committed state onto the issue, when it is the state of `origin/main`.
3. **Fold** the Results and the observations into the state.
4. **Act.** Make the remote effects that are due in the state just folded.
5. **Decide.** Fold the outcomes of the effects, apply the commands, and request the next task. Commands and effects that race a moved or paused record are reported but not folded. Commands and conversation history are data, and only a command that authorizes and matches the record revision is applied.
6. **Launch** the runs of the tasks whose task file was on `origin/main` when the tick started. A task this tick requested is launched by a later tick.
7. **Write** the changed records into the checkout.

### One read of GitHub

`collect.ReadOnce` keeps every answer of the first step, so no later step asks GitHub for it again. Three things still reach GitHub after the first step:

- the writes, and the reads that decide and confirm them;
- everything read after an effect was made, since the answers from before it are dropped;
- a detail that only the decision shows is needed: the log of a failed job, the workflows of a head on which no CI ever started, or the release that contains a merge.

The answers last for the tick. What a later tick needs of them is folded into the record of the contribution under `.state/contributions/`.

A tick reads the run of the requested task, and for three days the runs of earlier tasks, whose Results are recorded as late. Each is read by the run id in its task file.

## Errors while a tick runs

- A failed read of GitHub skips the issue or the contribution until the next tick, without a pause.
- An unexpected error in one contribution takes `pause_on_processing_error` for it. A tick pauses one contribution this way: an error in a second one may be a bug of the pipeline, so nothing is written for it and the run fails.
- Any other error fails its issue: none of its lifecycle changes are written, and the run fails.

The other issues go on in every case, and what they changed is committed. The report names the issues under `skipped_issues` and `failed_issues`.

## Worker reports, history and conversation

Accepted task Results retain trusted report evidence and the conversation relevant to the task. Feedback is bound to the observed head, carried by the next task, and cleared only by the row that accepts the response.

## Stop and resume

`pause` preserves phase but clears requested work; `park` ends the generation; `abandon` closes it. Resume first clears a pause, then a second applicable resume can leave a human wait. A stop never holds a task or Result for later publication.

## Commands

Use `/upstreaming pause`, `resume`, `park`, `refresh`, `abandon`, `submit-upstream`, `retract-pr`, and `track` only where the table admits them. Commands that authorize new work require the current revision; stop commands and `track` may use a stale one or, for `track`, none. `request-handoff`, `approve-handoff`, `register-upstream-pr`, `block`, `approve-scope`, `provision`, `restart`, `clarify`, `revise-scope`, and `force-develop` are retired.

## Tracking issue entries and the status page

The tracking issue receives lifecycle events that need human action; the status page presents all committed events and state. Both are projections of the ledger, never alternate write paths.

The entry of a verified release links each release it names: the PyPI page of that version of the distribution, or the GitHub release for a contribution without PyPI distributions.

## Tracking issue status and labels

Issue and project status follow the table state. The controller restores the expected status and labels on later ticks; do not change them by hand to steer a contribution.

### Links footer

The issue footer links the tracking issue, fork, pull requests, and status page. It is a best-effort projection and does not affect lifecycle state.

### Project status

The organization project mirrors lifecycle progress, including human waits and submission readiness. It is informational; the state record remains authoritative.

The ids of the project, of its `Status` field and of the options are read once per tick, for all issues (`issue_status.read_board`). The record of the contribution names the item of its issue (`tracking_issue.project_item_id`), and the first step reads the current status of that item. An issue whose record names no item, or one that is gone, is added to the project, which returns the item it already has if there is one, and the id is recorded. A status changed by hand is set back by the next tick.

### Archived issues

Archiving the item of a tracking issue on the organization project suspends its contribution. Each tick then makes one read for the issue, of whether the item is still archived, and nothing else: the tracking issue, the development PR, the upstream PR, the CI and the task runs are not read, commands are not applied, no task is launched, and nothing is written to GitHub. A planner or worker run that is already going is not cancelled.

The record holds this as `tracking_issue.archived`. It is not a lifecycle state: phase, activity and revision do not change. The first tick after the item is unarchived sets it to `false` and does everything it does for any other issue, including the commands posted and the Results produced in the meantime. A Result whose artifact expired by then is recovered as a lost one.

When the item cannot be read, the recorded value holds. The item of a contribution whose record names none, or one that is gone, is looked for through its issue, and its id is recorded. An issue without an item on the project counts as unarchived.

### Closed tracking issues

Closed tracking issues can still receive applicable `/upstreaming` commands. Parked or abandoned contributions use their state and labels, not issue closure, to determine what may happen next.

## Reminders

`record_reminder` is a rule for pending human actions in gate, human-wait, and locked states. It follows the policy business-day interval and changes neither the state nor its pending action.

## Requesting upstream submission

At `handoff.awaiting_submission`, an authorized human posts `/upstreaming submit-upstream revision=N head=FULL_SHA`. The command binds the reviewed development head and starts the submission rewrite; it does not open an upstream PR.

## The submission rewrite

The rewrite task prepares a reviewable upstream series and package text. Trusted code verifies it before the controller writes the upstream branch; failure, expiry, or a failed clean-head check returns work to the table-selected recovery path.

## The handoff effects

In `handoff.preparing`, the controller read-backs the clean upstream branch, its CI, and the submission package. It records a row only after the matching read-back, retries calls within `github_failures`, and waits for a human when that budget is exhausted.

### The submission package

The package is one marked tracking-issue comment containing the reviewed title, description, and human submission link. It is posted once and requires no automated upstream PR creation.

## Record schema and its migration

`scripts/check-state.py` validates every committed record against `schemas/contribution.schema.json`. Shape changes require a one-shot migration in the same change; the controller does not read an invalid prior shape as ordinary state.

### The migration job

`python -m pipeline migrate` runs pending migrations before a tick, validates their staged state, and commits their state changes with removal of the migration files, then pushes that commit as a tick pushes its state commit (`--push`). If migration fails, the tick does not run; the workflow token is never a fallback for an App token.

### The history keeps its names

Committed events remain historical facts. Readers map historic lifecycle names only for display and compatibility; they never rewrite past event records.

## Branches

Each contribution uses `riscv64-dev` for development and `riscv64` for the upstream PR. Automated writers use only the phase-specific branch and never write the upstream base branch.

## Remote effects

The controller, not workers, provisions forks, opens development PRs, starts or reruns CI, writes the upstream branch, and posts the submission package. Each effect reads first, writes only when absent, and records a lifecycle row only after a matching read-back.

### Dry run

`python -m pipeline tick --dry-run` reads and decides normally but sends no write, mint, dispatch, or state commit. Its report lists proposed writes and un-folded effect outcomes.

### Fork provisioning

Provisioning creates or verifies the dedicated fork and `riscv64-dev` at the bound base before planning begins. When two due requests can take the same fork, the older one goes first and the other waits. Temporary failures consume `github_failures`; definite clashes or exhausted retries enter the table's human wait.

## Checks

Run `uv run --locked python scripts/check-lifecycle.py` and the relevant tests. The lifecycle check verifies table structure and generated references; `tests/test_engine.py` derives transition coverage from the table.
