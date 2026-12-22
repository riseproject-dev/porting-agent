---
title: Known Gaps
parent: State Machine
nav_order: 4
permalink: /state-machine/known-gaps/
---

# Known gaps between the code and the table
{: .no_toc }

The [Lifecycle Table]({{ '/state-machine/table/' | relative_url }}) is the source of truth. The places below are where the code does not yet do what the table says, or where `lifecycle check` does not yet catch a violation. Each entry names the table rows involved and the behavior the table requires. Remove an entry in the change that fixes it.

<details open markdown="block">
<summary>Contents</summary>
- TOC
{:toc}
</details>

## A question of a submission rewrite is a failed verdict

- **Where:** `handoff.preparing` while its rewrite task is requested, `accept_submission_rewrite` and the failed rewrite verdict; `submission.check_rewrite`; the worker prompt of the rewrite.
- **Today:** a development, repair or revision worker that needs a decision of a human delivers `needs_clarification`, and `require_clarification` waits for the answer (`answer_question`). The submission rewrite has no such outcome: the worker prompt tells it to deliver a `fail` verdict with the question as its reason, which is a failed rewrite, recorded as submission evidence and shown as a failure. A reminder of an `answer_question` wait names the action and not the question, which only the first entry shows.
- **Table:** `require_clarification` exists in `development.agent_running` and `upstream_review.agent_running` only.
- **Required:** a row of `handoff.preparing` (or the handoff gate) that waits for a human answer when the rewrite asks a question, and the question in the reminders of the wait.

## Release acceptance has no recorded PyPI contract

- **Where:** `release_wait.idle`; `release.acceptance_contract` and the release observation in `pipeline/observe_ci.py`.
- **Today:** the PyPI acceptance contract (frozen matrix rows) is read from the target contract the record names (`target_contract_id`), but nothing records a target contract. A record without one is decided on its own channel: the PyPI release of its `distributions` (a linux riscv64 wheel of the first release that contains the merge), else the GitHub release of its upstream repository. The matrix of interpreters, ABIs, and libc floors is therefore never checked for a live contribution. A named contract with no distribution or row takes `require_release_intervention` with `release_contract_missing`, whose resume returns to `release_wait.idle` and asks again.
- **Table:** `verify_release` requires verified release coverage that satisfies the acceptance contract; `release_wait.*` has no other exit.
- **Required:** a producer of the frozen release matrix (the target contract's distributions and rows) for a project that releases to PyPI, and a table decision on how a contribution leaves `release_wait` when the release can never be verified (today only `/upstreaming` commands close it).

## Release verification does not run the install probe

- **Where:** `verify_release` in the release observation; `pipeline/probe.py`.
- **Today:** release coverage is verified from release metadata and from the provenance of the release tag (it must contain the merge commit). With a target contract, the official PyPI metadata is checked: non-yanked wheels with a sha256 digest, uploaded after the merge, whose tags cover every row. Without one, which is every record today, two other paths are used. A record that lists `distributions` takes, for each distribution, the oldest official PyPI release uploaded after the merge, whose tag contains the merge commit, that has a non-yanked linux riscv64 wheel. No digest or row is checked. A record with no distributions takes the oldest GitHub release of its upstream repository that was published at or after the merge, whose tag contains the merge commit, and that has an asset whose name says linux and riscv64. Prereleases are skipped unless the repository has no stable release, and at most 20 candidates are read. Nothing is downloaded, inspected, installed, or imported. The evidence record's limitations say so ("the wheels are not installed" for PyPI, and that the release assets are matched by name and not downloaded or run for GitHub).
- **Table:** `verify_release` requires "verified release coverage satisfies the acceptance contract".
- **Required:** a decision on whether release acceptance requires the install-and-import probe in a clean target environment, then a trusted probe run before `verify_release`.

## Release coverage is read from PyPI and GitHub releases only

- **Where:** `release_wait.idle` (`verify_release`, `require_release_intervention`, `record_release_incomplete`); `pipeline/release.py`.
- **Today:** the release observation reads PyPI for a record that names a target contract or lists distributions, and the GitHub releases of the upstream repository for one that does neither. A project that releases only through another channel (crates.io, npm, Go modules, Maven, container images, distribution packages) is never verified from that channel, and a GitHub release is accepted on the name of an asset (`linux` and `riscv64`), and a PyPI release without a contract on the platform tag of a wheel, not on its content.
- **Table:** `verify_release` requires verified release coverage that satisfies the acceptance contract, whatever channel the project releases through.
- **Required:** a trusted reader of the other release channels the plan records in `project.release_channels`, and a check of the artifact itself (download and run, or its checksum).

## A workflow decision holds until the controller configures the workflows again

- **Where:** `provisioning.configure_inherited_workflows` (from the provisioning pass and the effects pass of `controller.yml`), and the writers that push a branch of the fork (the push job of a worker run, `fork_push`, and the build of the upstream branch).
- **Today:** a workflow is enabled or disabled per path for the whole fork, from its copy at the fork's default branch (once, when the controller provisions the fork) or at `riscv64-dev` (when the controller opens the development PR or starts CI on it). Between those calls nothing reads the workflows again. The push of a worker run lands before any check of its content, with `workflows: write` when its commits touch a workflow file, so a pushed workflow change, whatever it holds, runs on that push with the token it asks for, until the controller next configures the workflows and disables it; the check after the push (`publisher.validate_update`) refuses only `pull_request_target`, `permissions: write-all`, a secret name the same workflow file does not reference at the base (or a use of the `secrets` context other than `secrets.NAME`) and untrusted event text, not `permissions: contents: write`, and its refusal does not undo the push. See [Agent isolation]({{ '/security/agents/' | relative_url }}#the-push-of-a-worker-run).
- **Table:** `provision_fork` requires the fork set up with its settings and workflow registration verified, and `open_development_pr` the development PR read back; nothing in the table reads the workflows of a pushed head.
- **Required:** the same check of the fork's workflows after every push to a branch of the fork, or a decision that the throwaway fork and its secret-free organization bound the risk.

## Shared runner tool directories still need hardening

- **Where:** default AWF mounts and later credentialed steps in the agent jobs.
- **Today:** planner and worker use standard AWF, with no model key (the API proxy mints Gemini tokens from the job's OIDC token) and no host Docker socket. The pinned runtime still shares writable home/tool paths with the runner. Replacing a shared executable used by a later credentialed host step remains an indirect route to credentials, including the job's OIDC token request credentials (`id-token: write`), with which such a step could mint a Gemini token of the service account while the job runs. Separate publication jobs keep App private keys and destination tokens off the agent runner. The repository audit still prohibits `GH_AW_*` credential overrides.
- **Table:** not a row of the table; a remaining trust-boundary gap.
- **Required:** audit shared executable paths and credentialed post-steps, make executable paths read-only, and avoid workspace-controlled code or configuration in those steps.

## The build daemon runs with seccomp and AppArmor unconfined

- **Where:** `scripts/build_daemon.sh`, started before the planner and worker agents.
- **Today:** the agents' rootless Docker runs in a non-privileged container as the runner's uid, sharing only `./fork` and its socket directory, on networks whose only egress is Squid (see [Agent Isolation]({{ '/security/agents/' | relative_url }}#the-build-daemon)). Rootless Docker needs seccomp and AppArmor unconfined on that container, so the agent, which fully controls the daemon, reaches more of the runner's kernel than from the AWF agent container; a kernel exploit from there would reach the runner's daemon and the job's credentials. The limits a build passes to `docker run` are not enforced, only the bounds of the daemon's container.
- **Table:** not a row of the table; a remaining trust-boundary gap.
- **Required:** a build daemon that keeps a seccomp profile, for example a confined microVM runtime that can run Docker, or an accepted-risk decision.

## Workflow commands in the agent step's output are not suspended

- **Where:** `worker.md` ("Suspend workflow commands around untrusted agent output" and its post-step); the "Execute Pi CLI" step of every agent job.
- **Today:** the Actions runner scopes `::stop-commands::` to the step that writes it (each step's handler creates its own `ActionCommandManager`), so the worker's pair suspends commands only in its own pre-agent step and post-step, not in the agent step between them. A line of the agent's output that starts with `::` can still issue a workflow command in the agent step: an annotation, a mask, a log group, a problem matcher, or an output of that step, which no job reads; the runner keeps `set-env` and `add-path` disabled. gh-aw's later steps that print agent logs suspend commands within themselves.
- **Table:** not a row of the table.
- **Required:** suspend workflow commands inside the agent step itself (around Pi's output), which gh-aw v1.5.4 does not offer, and remove the worker's pair, which protects nothing.

## An accepted Result whose report cannot be stored pauses the contribution

- **Where:** `worker_report.evidence`, `tick.report_evidence` in the folds of the five accepting rows of `tick.REPORT_VERBS` (`record_pushed_patch`, `record_pushed_revision`, `accept_submission_rewrite`, `request_ci_rerun`, `require_reviewer_answer`), and `tick.late_report_evidence` in the folds of a late pushed Result.
- **Today:** a success Result of a task that carries a history always has a report the gate accepted. When the reconciler finds that report missing, unreadable or invalid in the `porting-publication` artifact, or cannot build its evidence, it raises `worker_report.ReportError` inside the contribution's isolation block: the tick takes `pause_on_processing_error` instead of the success row, with a reason that names the task. The pause is specific to that contribution (`isolation.ContributionPause`) and any number of them in one tick stop nothing else. The pause clears the task, so that Result takes `record_late_effect` the next tick, whose event records that its report could not be stored, and the artifact is not acted on again; a head it pushed is seen only by head observation after the resume. The report itself cannot be recovered from that artifact.
- **Table:** these rows store the report of the task as `worker_report` evidence; no row folds a success Result without its report. Every row of a Result that nothing accepted (the two rows of a pushed head a check rejected, `reject_pushed_patch` and `reject_pushed_revision`, and the rows of a rejected, stale, blocked or unusable Result) stores what report it has and is taken whatever the report is.
- **Required:** a table decision on an accepted Result whose report is lost after the gate (for example a row that folds it with a recorded loss).

## A push that landed and whose Result is lost is recorded without its checks or its report

- **Where:** the `push` job of `worker.md` (`fork_push push` and `check`), `tick.fold_patch_result`, and the observation of the fork head (`observe_ci`).
- **Today:** a push whose push job reports it failed is decided by the branch, which the controller reads: a head that landed is recorded by `reject_pushed_patch` or `reject_pushed_revision` and the next task starts from it. A push job whose runner is lost after its push and before it uploads the `porting-publication` artifact (which it uploads even after a failed step) leaves no Result at all, so nothing names the head it pushed. That task is without a usable Result (`allocate_task_retry`), and the push job of the next run finds the branch at another head than its task expects and returns it as stale, so one worker run is spent to find the head. The head is then recorded without a charge: in development by head observation in `development.fix_needed` (`record_head_change`), in upstream review by the fold of that stale Result (`replan_revision`), and the next task starts from it. The checks after the push never ran on the recorded head, CI runs on it, and the report of the task that pushed it is never read, so a repair after failing CI on it reads the CI without the report of the worker that left the head. In upstream review the same row records a head that was pushed from outside the pipeline while a revision task was due or running, which `upstream_review.waiting_ci_or_review` sends to a human (`record_head_change`).
- **Table:** `allocate_task_retry` and `exhaust_failed_tasks` fold a task without a usable Result; no row reads a report from anywhere but a folded Result; `record_head_change` and `replan_revision` record a head no check read.
- **Required:** the report and the outcome of the push uploaded before the checks (for example in a separate artifact the reconciler reads), and a read of the branch when a task of a state that is not observed ends without a Result, so that no worker run is spent to find a moved head.

## A failure of the pipeline after the agent is charged to the task

- **Where:** `pipeline_failure.classify`, `tick.task_run_recovery`, and the jobs after the agent of `worker.md` and `planner.md` (`safe_outputs`, `push`, `record`, `continuation`).
- **Today:** only a run that failed before its agent ran (`Execute Pi CLI` skipped), in a step that does not depend on the contribution, or in its `activation` job, a run whose agent step failed with no request answered by the model provider, and a run whose session the provider ended with a refused request before a Result, are held and later reallocated without a charge (`reallocate_after_pipeline_failure`). One failure after the agent is the pipeline's too (`pipeline_failure.SAFE_OUTPUTS_STEPS`): a task file the planner's gate cannot resolve. Any other run whose agent ran and whose later job failed for the pipeline (another failed `safe_outputs` step, a gateway that stopped, an artifact that was not uploaded) is read like any run that ended without a usable Result: the task is retried and charged to `failed_tasks` and `task_total` (`allocate_task_retry`), or waits for a human once `failed_tasks` is spent (`exhaust_failed_tasks`).
- **Table:** `reallocate_after_pipeline_failure` is taken for a task whose run failed before its agent for a failure of the pipeline; `allocate_task_retry` and `exhaust_failed_tasks` are refused for it.
- **Required:** classify the failures of the jobs after the agent that the contribution cannot cause, and hold and reallocate their task the same way.

## The review loop's verdict is reported by the run it reviews

- **Where:** `worker.md` (the review loop of its prompt), `review_loop.check`, `worker_gate.validate`, `fork_push.check`.
- **Today:** the worker launches its own reviewers (foreground `pi-subagents` children of its process), writes their context and records their findings in its report. A prompt-injected or careless worker can under-report, drop a P0 finding, or skip a round, and the reviewers run inside the same AWF sandbox as the process they review, with read-only tools and no destination credential. Trusted code checks the shape of the report, that a round ran, that the digest the report gives for the last round is that of the mbox it delivered, which must be the series of the pushed commits, message and diff (`fork_push.series_problem`), and that no P0 finding is open or closed by the round that raised it. For a rewrite the same holds for the digest of its title and description. The digests are the worker's own claim: trusted code cannot verify that the reviews happened or that the reviewers read that series, and the worker reports its own review. Trusted code does refuse a self-declared review that the structure of the run does not bear out: `reviewers_unavailable`, or rounds that the agent's stdio log does not show as successful `reviewer` launches (`review_loop.reviewer_launches`), is a failed check of the pushed head (`reject_pushed_patch`, charging `failed_tasks`), and for a submission rewrite a failure of the pipeline (`unreviewed`, nothing charged). Every check runs after the push, so the unreviewed series is on the branch whatever the check decides. The log is the agent's own output, so a worker that forges tool events is not caught, and an absent log (the artifact was not downloaded) decides nothing: the push job warns and the review is then judged by the report alone.
- **Table:** `record_pushed_patch` and `reject_pushed_patch` of `development.agent_running` state that a pushed head whose review loop left a P0 finding open, or reports none, is rejected and returned to repair.
- **Required:** an independent check that the loop ran on the pushed series (for example the reviewers' own Results from runs of their own), or a decision that the worker's account is enough.

## The review loop comment is posted once, without retry

- **Where:** `scripts/review_loop.py` (`comment`), the step "Post the review loop summary on the pushed commit" of `worker.md`.
- **Today:** the summary of the loop is posted as a comment on the pushed commit by the push job after the push, with the push token, once. A failed post is only logged: no receipt, no alert, no later attempt. A contribution whose post failed has no summary on its development PR.
- **Table:** not a row of the table; the post changes no state.
- **Required:** nothing, by the owner's decision that a failed post is only logged.

## Edits whose last editor is unknown, and thread state

- **Where:** `conversation.fresh_items` and `conversation.read_place`.
- **Today:** the REST API does not name who last edited a comment, a review or a description, and the collector reads no GraphQL (whose `userContentEdits` would name the editor). On the control repository and the fork, write access is part of the command authority's trust: an edited description, comment or review of an authority account steers whoever edited it. On the upstream PR, an authority account's comment or inline comment edited after it was written, and a new version of its review or description, is recorded with `authority` false (`edit_unverified`) and never steers, even when the owner edited it: the owner steers again by writing a new comment, and the version recorded before the edit still steers. A comment there edited before it was first recorded is not trusted either (its `updated_at` differs from its `created_at`), but a review carries no edit time, so one edited before it was first recorded looks unedited and is trusted. The state GitHub gives only through GraphQL (whether a review thread is resolved or outdated, whether a comment was hidden as off-topic or spam) is not in the conversation ledger.
- **Required:** a read of the last editor (GraphQL `userContentEdits`) so that an edit on the upstream PR by the author steers and an edit by anyone else does not, and a read of the thread and hidden state, recorded as new versions of their items.

## Failed GitHub calls are counted across effects

- **Where:** `decide._count_failed_call`, `decide._effect_waits`, `effects.calls_spent`, the budget `github_failures` of `lifecycle.BUDGETS`.
- **Today:** `budget.github_failures` is started again only by the row that confirms an effect (`provision_fork`, `open_development_pr`, `confirm_clean_head`, `confirm_submission_package`), by a tick that reads the upstream while every counted failure is a failed read, and by the resume that names it. A record that leaves the state of an effect by another row (`return_for_repair`, `expire_submission_rewrite`) keeps the count, so the next effect of the contribution, also another kind of effect, starts with the failed calls of the earlier one and reaches its human wait after fewer failed passes. The counter also holds the failed reads of the upstream of the same step: in `development.fix_needed`, failed reads can bring the count to the limit before any call of the development PR failed, and `effects.calls_spent` then reports the calls as spent, so the wait `development_pr_not_opened` can be entered for reads that failed. A successful read does not start a count that holds a failed call again.
- **Table:** `github_failures` counts the failed GitHub calls and reads in a row of the step the contribution is in, starts again on the first success, and its exhaustion names what kept failing.
- **Required:** start the count again when the step it counted stops being due, and decide the exhaustion of a failed call from the failed calls alone (`budget.github_failures.count` minus `reads`), or a decision that one count per contribution is meant.

## The observed development head never reaches the tick

- **Where:** `tick._tick_issue` (`observed_dev_heads`), `decide.pushed_head_without_pr`, the head check before a task is requested in `development.fix_needed`.
- **Today:** `tick._tick_issue` takes the observed head of the development branch from the observation entries that carry `development: true`, and no observation writes that key, so the tick always gets an empty map. In `development.fix_needed` the controller uses the recorded head: it opens the development PR for the recorded head, and it does not defer a task because the branch is at another head than the recorded one.
- **Table:** a head on the development branch that differs from the recorded one is recorded (`record_head_change`) before a task is requested, and the development PR is opened for the head on the branch.
- **Required:** have the CI observation mark its development entries, or read the observed head from the entries the observation writes today.

## A review written while a worker runs is lost when the worker pushes

- **Where:** `conversation.feedback_for_head`, `collect._review_feedback`, the observation of `development.agent_running` and `upstream_review.agent_running` in `pipeline/observe_ci.py`.
- **Today:** review feedback is bound to the recorded head by the commit it names or by the time it was written, compared with the committer date of the head. The running states are not observed, so a comment written on the head a task started from, while its worker runs, is not read then; once the worker pushes, the new head was committed after the comment, the comment and its review name the earlier head, and the comment is never read. The committer date also stands for the time the head reached the branch: a comment on an earlier head written between the commit and the push of the current head is read as feedback on it.
- **Table:** `record_actionable_review` records authorized actionable review feedback on the development PR and the upstream PR; no row drops such feedback unread.
- **Required:** bind a comment to the head the branch held when it was written (the time the head was recorded or observed, `record_head_change` and `record_pushed_patch`), so a comment written during a run is read on the next head.

## The HTTP cache is restored from a cache every job on main can write

- **Where:** the "Restore the HTTP cache" step of the `tick` job in `controller.yml`; `pipeline/collect.py` (`collect.configure`, `python -m pipeline tick --http-cache`).
- **Today:** the cache of the controller's reads is restored from `actions/cache`, which jobs running on `main` can write. AWF excludes the Actions runtime token from Pi, but cache entries still lack trusted-producer authentication and runner compromise remains a risk. An entry planted with a real validator (`ETag` or `Last-Modified`) and a forged body is served after a 304. Every read of the tick goes through the cache, the read-back of a remote effect included, so a forged entry can also make an effect look confirmed. The open-time checks of `pipeline/collect.py` (rows without validators, null or future expiry, unreadable rows, redirect aliases, the 256 MiB bound) do not detect it. The owner accepted this risk.
- **Table:** not a row of the table.
- **Required:** a signature over the file, made and checked with a key only the `tick` job holds, or sandboxing the planner and worker agents so that they cannot reach the runtime token.

## A planner or worker run queued for a runner is waited for until GitHub cancels it

- **Where:** `tick.task_run_recovery`, the planner and worker runs.
- **Today:** the time a run waits for a runner is never charged. A planner or worker run that is listed and whose jobs have not started is waited for, with no bound and no deadline, until it starts or GitHub cancels it (a run queued for 24 hours); a run that ended before any job started is then reallocated free.
- **Table:** a run that has not completed is waited for; `reallocate_after_pipeline_failure` is taken for a task whose run never started a job.
- **Required:** a decision on how long an agent run may wait for a runner, and whether the controller cancels it and launches it again free.

## A run beyond the newest hundred is not found

- **Where:** `collect.task_runs`, `tick.task_run_of`, `tick.task_launches`.
- **Today:** the controller finds the run of a task by its name among the newest 100 runs of each of the planner and worker workflows. No cap bounds the runs in flight, so a run that stays in flight while more than 100 runs of its workflow are created after it is no longer listed: its task reads as a task whose run never started and is retried within `failed_tasks`, and a Result the run delivers later is recorded as a late effect.
- **Table:** "the run of the task ended, or never started, without a usable Result" holds for a launched task whose run is not listed 30 minutes after its launch.
- **Required:** a direct read of the run of a launched task by the run id the dispatch answered (`run_id` of its task file) instead of the listing; the id is recorded, but nothing reads the run by it yet.

## A launch whose state commit is not pushed can be launched again

- **Where:** `pipeline.tick._run` (the launches of the tick before its state commit), `tick.task_launches`, the step "Push the state commit" of `controller.yml`.
- **Today:** a tick dispatches the runs of the tasks it selected and records each launch (`active_task.launched_at`, `run_id` of the task file) in its state commit, which a later step pushes. When that push fails (the state on `main` moved while the tick ran, `main` kept moving through every attempt of `state_commit.push`, or GitHub refused the push) the record of the launch is lost, and the next tick selects the task again: it is not launched twice when the listing of runs already shows the run under its task id (`spent_tasks`), but GitHub's run listings lag behind a dispatch by up to minutes, and a tick in that window dispatches a second run of the same task.
- **Table:** a task id that already has a run is never launched again.
- **Required:** a read of the run by the id the dispatch answered, or a record of the dispatch that outlives a failed push, before a task is launched again.

## The shared code and the controller are one package

- **Where:** `pipeline/` and the planner and worker modules of `scripts/`; no table row.
- **Today:** the foundations the planner and worker modules use import controller code: `pipeline.collect` imports `handoff`, `intake`, `conversation`, `commands` and `scripts.ci_rerun`; `pipeline.handoff` imports `scripts.submission` and `scripts.fork_push`; `pipeline.isolation` imports `collect` and `state`; `pipeline.state` imports `migrate`. The imports form cycles across `pipeline/` and `scripts/`, so the code a planner or worker run needs cannot be separated from the controller, and both live in one package.
- **Table:** the table does not mention the layout of the code.
- **Required:** move each function to the module that owns it so the foundations import no controller code, then split the shared code into a package the controller and the workflow modules both import, with no import back.

## The status of a tracking issue depends on a GitHub preview and is set after the state commit

- **Where:** `issue_status`, called by the projections of the tick (`pipeline.steps.projections`); no table row.
- **Today:** the status is projected onto the tracking issue by the tick that finds the state commit on `origin/main`, with a best-effort write that a failure leaves for the next tick; GitHub issue statuses are a public preview, so a repository outside it gets the labels only and a warning per run. GitHub also moves statuses by itself (a linked pull request, an assignee), so the status can differ from the lifecycle until the next tick sets it back, and the next tick may move it again. The status of the issue in the organization project "Porting Agent" is projected by the same step, with the same best-effort writes, and the project's own workflows can move it the same way.
- **Table:** the table does not mention the status or the project status; every `handoff` state maps to `In review` although the upstream PR is not open yet, as decided by the owner.
- **Required:** none for the lifecycle; once the API leaves the preview, the version header and the preview warnings can be dropped.

## The links footer can overwrite an edit made while it is written

- **Where:** `issue_status.project_links`; no table row.
- **Today:** the footer is computed from a read of the issue made right before the `PATCH` that writes the whole description, since GitHub offers no conditional write of an issue. A human edit saved between that read and that write is replaced by the description that read returned, with the new footer.
- **Table:** the table does not mention the footer.
- **Required:** none for the lifecycle; a conditional write of the description, once GitHub offers one, closes the window.

## The fork resources of a contribution withdrawn for a deleted tracking issue are kept

- **Where:** `withdraw_deleted_issue`, `decide.tick`.
- **Today:** the withdrawal closes the record and releases its task; the fork, `riscv64-dev`, and an open development PR are left as they are, like those of every other withdrawal.
- **Table:** `withdraw_deleted_issue` ends the contribution from every non-terminal state and names no cleanup.
- **Required:** none for the lifecycle; a person closes the development PR and deletes the fork resources if they are not wanted.

## Readings to confirm

These follow the literal reading of a decision and are kept until a decision says otherwise:

- "The pipeline code changed since the pause" (the controller's `resume_pause`) compares `paused_at_commit` with `tick.pipeline_version`, the SHA-256 of the top-level git tree of `HEAD` without `.state`, not with a commit: the controller checks out one commit, where the last commit that touched the code cannot be read. Any change outside `.state` counts, documentation included, and a run where git cannot read the tree resumes nothing.
- A loaded record that breaks an invariant other than the development PR of `development.waiting_ci` heals by the controller's stop (`invariant_violation: ...`), not by a row of its own; the alert and the report name the invariant.
- Feedback that is pending when CI passes is answered by a repair task even when a human push to the development branch may already have addressed it; its worker can answer each item without a change (`answer_feedback`), and a `no_change` outcome that leaves an item without a response counts as `reject_patch_proposal`.
- The answers of `answer_feedback` are posted best effort, like the responses of a pushed patch: when the feedback response token cannot be minted or a reply fails, the row is still taken, the answers are only in the stored report and `feedback-responses.json`, and nothing posts them again.
- "The run of the task ended, or never started, without a usable Result" holds for a launched task whose run is not listed 30 minutes after the launch (`lifecycle.TASK_RUN_START_MINUTES`), also when the launch step of the controller failed for the pipeline: such a task is charged `failed_tasks`, not reallocated free. For a completed run it holds when a publication collected in the tick names the task and left it requested, when the run ended (or is gone) without an unexpired `porting-publication` artifact, or when the artifact exists but was not collected within 60 minutes of the end of the run; while the run is not ended or was not read, nothing is decided and nothing is charged.
- "The failed jobs are rerun on the exact head" (`request_ci_rerun`) holds for a receipt `rerun` (the new attempt of every run read back), and also for `superseded` (a run on the head is in progress on a later attempt, or the run the recorded evidence names has a newer attempt, and no other completed run on the head holds a failed job) and `nothing_to_rerun` (no failed job on the latest attempts): the row is taken and charges `test_reruns` and `failed_tasks`, and with nothing rerun the same failing evidence is recorded again by `record_ci_failure`. A `no_change` outcome without a valid receipt, where `request_ci_rerun` applies, is read as a task without a usable Result (`allocate_task_retry`, `exhaust_failed_tasks`); this holds for the `no_change` Result of a `development_patch` task as for a `development_repair` task, since the push job of the worker run reruns for both (`ci_rerun.DEVELOPMENT_WRITE_TASKS`). The `task_total` charged when the task was allocated is not refunded.
- `rerun_interrupted_ci` is not taken while the contribution is paused or while a rerun the record asks for (`ci_rerun`) is still to be requested: the observation reads CI again. A rerun that is stale, refused, or requested and not read back clears `ci_rerun` and takes no row; one that failed before its fork token was obtained keeps `ci_rerun`, and the next pass reads again, with no bound of its own while those reads keep failing; the next observation of interrupted CI takes `rerun_interrupted_ci` again, charging `test_reruns` again, or `exhaust_test_reruns`. No rerun is requested for a paused contribution, and the first effects pass after `resume_pause` requests the rerun the record still asks for. This holds in `development.waiting_ci` and in `handoff.preparing` while the tests of the clean head are due; there, passing CI on the clean head behind a rerun still to be requested keeps the wait, as it defers nomination in development. A failed rerun is not counted in `github_failures`.
- "A required CI job on the exact head was cancelled or lost its runner" reads a lost runner from the failure-level annotations of a failed job against fixed messages (`ci_rerun.RUNNER_LOST`, pinned by `tests/fixtures/runner-lost-annotations.json` with the messages GitHub documents); they have not yet been checked against the annotations of a real lost run of a contribution fork, so until the owner confirms them a lost runner may still read as an executed failure (`record_ci_failure`), while a cancelled job is rerun. A blocking job that no required pattern names and that lost its runner is interrupted too: unclassified, the gate reads it as failed, so development never nominates a head with it. A workflow could write such an annotation to obtain reruns, bounded by `test_reruns` and then a human wait.
- The development PR of a pushed head is due only while the record has none (`effects.pr_head_due`); a record that changes between two passes stops being due and nothing is closed for it. A failed read of the branch is not counted, so a branch that stays unreadable never reaches `exhaust_github_failures` by the calls of the development PR. The exhaustion row is decided from the head the effect of the same run read; a row the tick could not take then is decided in later runs from the recorded head and the pushed head of a deferred Result only. A failed call does not prove the PR was not created: the next pass adopts an open PR that carries this contribution's marker, of any revision or head. In `development.fix_needed` the PR is opened only while `task_total` remains: while it is exhausted the pass makes no effect (a deferral in the report), and the task loop takes `exhaust_task_total`.
- The effects pass and the provisioning pass work on the committed records, before the commands of the tick are applied: a `pause` or `park` posted but not yet consumed does not stop the effect of that run. Its outcome is not folded for the paused or moved record, and the next pass makes none for it.
- A PyPI release is a candidate only when every file of it was uploaded at or after the merge time and its tag `v<version>` or `<version>` contains the merge commit; for several distributions every one must be covered. A distribution PyPI does not know needs an operator. A GitHub release (for a record with neither a target contract nor distributions) is a candidate when it is a published, non-draft release published at or after the merge and its own release tag contains the merge commit. Only stable releases count unless the repository has none, and at most the 20 oldest such releases are checked. While none of them contains the merge, no row is taken. A failed read is retried by the next tick.
- The submission package's title and description are the reviewed ones; a reviewed title that is empty once cleaned is `Add riscv64 support`. The package states in the comment, not in the description, how many required CI jobs passed and on which head.
- The controller posts the submission package only while the upstream branch resolves to the clean head; a package already posted is found by its marker and read back without that check.
- An upstream branch that is missing when the fork cannot be read under its recorded id is not a moved branch: the read is a failed call, counted in `github_failures`. A branch that moves after the package is posted is not read in `handoff.preparing`; the locked wait verifies the upstream PR at the exact clean head.
- `/upstreaming retract-pr` takes the revision and the head only. The spec's form also carries `reason="..."`, but `retract_submission` reads no reason, so the grammar refuses it.
- The submission package names the revision of the record when it was posted in its `retract-pr` command; after a pause and its resume, the command of the latest tracking-issue entry carries the current revision, as the package states.
- The submission package asks for no change to the series: a change the contribution policy needs (a CHANGELOG entry, a commit sign-off) withdraws the package with `retract-pr`, and only steps outside the series (such as signing a CLA) are the human's before submitting.
- In the proposed title and description every at sign that could start a mention gets a word joiner (U+2060) after it, whatever the Markdown around it, so the upstream pull request notifies nobody; the package says so.
- A worker reproduction is the build and test run directly in the exact riscv64 image (`docker run --platform linux/riscv64` of the exact reference); the worker gate accepts `patch` and `no_change` only with a passing direct command. `gh act` is optional, its workflow and runner-mapping evidence is recorded only when used, and its failure is advisory: it never blocks an outcome whose direct commands passed, and alone it is no reproduction infrastructure blocker. A proposal or `rehearsal` evidence stored with `workflows` and `runner_mappings` (such as `rehearsal-closeio--ciso8601--1-r3-44982902579`) stays valid.
- A plan stored before the contribution guidelines were part of the contract (schema version 1, such as the plan of `closeio--ciso8601/1`) stays the verified plan of its record: it records no measurable rules, so the worker gate checks no commit rule for it. A new planning run, a refresh included, must record them, and the gate refuses a plan of version 1 from any planning run after the change, also one recovered from an earlier run.
- A `reason` is bounded at intake to 2000 characters as stored, where each U+2014 counts as the two hyphens it is stored as; a longer one rejects the command.
- A plan below schema version 4 records no series requirement, so nothing is checked before nomination for it. That is true of the live `closeio--ciso8601/1`, whose missing CHANGELOG entry is found by the submission rewrite or its review and returned as feedback.
- A series too large to read in one comparison (more than 50 commits, or 300 files or more) is nominated without its series requirements checked; the event of `nominate_for_handoff` says so, and the submission rewrite and review remain the check.
- When actionable feedback is already pending as CI passes, `return_for_feedback` applies first, and the series requirements are checked the next time CI passes, at the cost of one possible extra task.
- Series requirements recorded as pending feedback are enforced by the worker gate only while the fork head is the head their evidence names: after a human push, the task carries the evidence without `context.series_requirements`, and the requirements are checked again the next time CI passes without pending feedback.

## A resume of a clean head whose CI cannot be dispatched asks again at once

- **Where:** `resume_handoff` and `require_clean_head_ci` in `handoff.waiting_human` and `handoff.preparing`; `handoff.clean_head_ci_missing`.
- **Today:** when the build of the upstream branch recorded the CI of the clean head as `unsupported` (the workflow of the recorded CI run has no `workflow_dispatch`, or a dispatch would reach a writing job) and no run of the clean head exists, the first observation after `resume_handoff` takes `require_clean_head_ci` again at once, because the recorded dispatch is unchanged. The ways out are a run on the clean head that a human starts on the fork, and `/upstreaming refresh` (`refresh_planning`), which plans again.
- **Table:** `resume_handoff` says that after `clean_head_ci_missing` CI on the clean head is observed again and its bounded wait starts again.
- **Required:** a resume after `clean_head_ci_missing` that waits the bounded wait again (or builds the upstream branch again) before it asks a human.

## A Result whose development PR cannot be opened loses its verdict

- **Where:** `exhaust_github_failures` in `development.agent_running`, `resume_development`, and `open_development_pr` in `development.fix_needed`.
- **Today:** the first pushed Result, accepted or rejected, is folded once its development PR is recorded. When the calls that open the PR are spent first, the task is cleared, so the Result is never folded. After the resume the PR is opened from `development.fix_needed` and CI is awaited on the head, also when a check made after the push rejected it.
- **Table:** `reject_pushed_patch` leads a rejected head to `development.fix_needed`, where a repair starts from it.
- **Required:** the verdict of the checks made after the push survives the wait for the development PR.
