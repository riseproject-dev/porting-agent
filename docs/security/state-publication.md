---
title: State Publication
parent: Security Model
nav_order: 3
permalink: /security/state-publication/
---

# State Publication
{: .no_toc }

<details open markdown="block">
  <summary>Contents</summary>
  {: .text-delta }
1. TOC
{:toc}
</details>

## `.state/` is authority

Committed lifecycle state under `.state/` on `main` is the authority for every contribution. Only schema-valid state may be published, in a plain fast-forward commit. Everything else (tracking issues, the status page) is a projection of it.

## The controller sequence

The controller's `migrate` and `tick` jobs are the only jobs that run in the `state` environment. The `migrate` job runs first (see [The migration job]({{ '/state-machine/engine/' | relative_url }}#the-migration-job)): when a one-shot migration ran, it makes one commit (`python -m pipeline migrate`), the state written and the removal of the one-shot migrations that ran, and a step of its own pushes it with its control token (`contents: write`); the push starts the next controller run, and the `tick` job is skipped. Otherwise the `tick` job mints one control token before its first read (with `contents`, `actions` and `issues` write when the policy's `read_only` flag is false, and read only otherwise), restores the HTTP cache, runs one tick (`python -m pipeline tick`), saves the cache, pushes the state commit of the tick, and uploads the report and the log. The tick works in a fixed order, and under a `read_only` policy it is a dry run: every write is logged and not sent, and nothing is committed.

1. **Project and launch.** Only when the state of the checkout is the state of `origin/main` (`pipeline.tick.durable`: no change of `.state/` in the checkout, and the `.state` tree of `HEAD` is the one of the tip of `main`), the tick projects that state onto the tracking issues and later, in step 3, launches the planner and worker runs of its committed tasks. A projection that fails does not stop the tick; the next tick makes it again.
2. **Observe.** The controller observes GitHub with the control token. Before that, only if `read_only` is false, it creates and sets up the fork of one request in `queued.provisioning` with destination tokens it mints itself, a write outside this repository whose outcome the tick reads back and folds (see [Fork provisioning]({{ '/state-machine/engine/' | relative_url }}#fork-provisioning)). Under the same condition and in the same step it makes at most one remote effect per contribution (a development pull request, a CI start or rerun, the upstream branch, or the submission package), reads the result back, and folds what it read (see [Remote effects]({{ '/state-machine/engine/' | relative_url }}#remote-effects)).
3. **Stage.** It deterministically stages local records. It launches the runs of the committed tasks the reconciliation selects (`task_launches`) and stages the run id each dispatch answered on its task file (`launch.record`), and posts the plan comment of each planning Result its collection recovered.
4. **Commit.** It writes the staged state into the checkout and makes one validated commit that changes `.state/` only, on top of `HEAD`, as the bot user of the App (`pipeline.commit`).
5. **Push.** A step of its own pushes that commit to `main` as a plain fast-forward with the control token (`python -m pipeline push`). When another commit landed on `main` while the tick ran, the commit is replayed on the new tip (see [Moving `main`](#moving-main)); when the state on `main` itself moved, the push fails the run, and the next tick computes the state again. The push starts the next controller run (`.state/**` is a push path of `controller.yml`), which projects the new state and launches the runs of its tasks; the chain ends at the first tick that commits nothing.

## How a commit is built and checked

`state_commit.build` builds the commit with a private index, so the working tree is never touched and unrelated files cannot ride along. Its parent is the expected `main` tip, and its tree is that tip's tree plus the staged state files. The commit of the `migrate` job (`python -m pipeline migrate`) is the one commit that changes anything outside `.state/`: it also removes the one-shot migrations that ran, the files `migrations/<name>.py` and `tests/test_migration_<name>.py` that the job removed from its checkout (`state.MIGRATION_FILE`). The publisher refuses to remove any other path, and `state.validate_state_diff` accepts outside `.state/` only the removal of exactly the files the job names. The same commit deletes the state files of a retired kind that its migration deleted (`state_commit.retired_from_checkout`, `state.retired_path`), and no other state file: `state.validate_state_diff` refuses the deletion of any state file the job does not name. The same commit is the only one that may rewrite an existing file of `.state/operations/`, the history of the operations a separate workflow once ran: the new content must be a JSON object without a credential, and a file is never added or deleted there.

The commit is validated against the trusted parent by `state.validate_state_diff` (the same check is available by hand as `python -m pipeline.state check-diff`). Publishing is refused unless the reviewed policy has `read_only: false`.

## The task file of a task

The controller commits the whole content of every requested task as one `task` evidence file `.state/evidence/task-<hex>.json` under `.state/evidence/`, in the same commit as the history of the task. A task is launched only once that commit has landed, as one planner or worker run with a plain `workflow_dispatch` whose inputs name the task and nothing more: `contribution_id`, `task_id` (the task's `active_task.dedupe_key`), `revision`, and `task_file`, the evidence id of the task file. The evidence id is derived from the task id, and the file is never changed or removed.

Every reader of the task of a run (the trusted pre-agent steps of the planner and the worker, and the trusted jobs after them) resolves it with `task_file.resolve` before it trusts anything in it. The run passes its inputs as environment variables (`CONTRIBUTION_ID`, `TASK_ID`, `REVISION`, `TASK_FILE`, and `GITHUB_SHA`), never interpolated into a script. The resolver reads the task file at the commit the run runs, so a later edit of state cannot change the content of a task that was launched, and records that commit and the SHA-256 of the file in the resolved task. It refuses inputs that are malformed or whose evidence id is not derived from the task id, a file over its bound or not JSON, a file of another kind or evidence id, a file that holds the fields of a resolved task, and a file whose contribution id, task id, or revision differs from the inputs.

## Moving `main`

State publication never force-pushes, merges, or uses a ruleset bypass, and never deletes a state file, except in the commit of a one-shot migration that retires a kind of the state (see [The migration job]({{ '/state-machine/engine/' | relative_url }}#the-migration-job)), which deletes exactly the files of that kind the migration names. When an unrelated commit lands and moves the tip of `main` while a job runs, the push of its commit is rejected, and the publisher (`state_commit.push`):

1. fetches the new tip;
2. refuses, and fails the run, when the tip changed `.state/`, or any path the commit changes, since the parent of the commit: that state was computed from the parent, and only the next tick may compute it from the tip;
3. replays the commit on the new tip, with the same changes, author, committer and message (`state_commit.replay`), and validates the complete candidate tree against the tip (`state.validate_state_diff`);
4. pushes again, at most 4 pushes in all (`state_commit.MAX_ATTEMPTS`).

A fetch of the tip that GitHub refuses or drops is sent again after 3 and then 6 seconds (`state_commit.FETCH_BACKOFF`); a third failure fails the publication with git's message, and the next tick publishes its own state.

A retry republishes the state commit only. It makes no remote effect again.

## The ruleset

The `protect-main-history` ruleset on the default branch forbids force pushes and deletion and has no bypass actors. Its full declaration is in [Repository Setup]({{ '/operations/setup/' | relative_url }}#bootstrap-resources).

## After the commit

Tracking-issue entries, failure replies, and reactions follow the commit and are repaired by a later tick when one fails. See [Recovery and Retries]({{ '/operations/recovery/' | relative_url }}#repairing-tracking-issue-output).
