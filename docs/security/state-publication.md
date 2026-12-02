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

The controller's `migrate` and `reconcile` jobs are the only jobs that run in the `state` environment. The `migrate` job runs first (see [The migration job]({{ '/state-machine/engine/' | relative_url }}#the-migration-job)): when a migration rewrote a state file, or a one-shot migration ran, it publishes one commit with its own control token (`contents: write`), the state written and the removal of the one-shot migrations that ran, starts a follow-up controller run with another (`actions: write`), and the `reconcile` job is skipped. Otherwise the `reconcile` job works in a fixed order.

1. **Observe.** The controller observes GitHub with the ordinary read token. In the same step and before that, only if `read_only` is false, it creates and sets up the fork of one request in `queued.provisioning` with destination tokens it mints itself, a write outside this repository whose outcome the tick reads back and folds (see [Fork provisioning]({{ '/state-machine/engine/' | relative_url }}#fork-provisioning)).
2. **Stage.** It deterministically stages local records.
3. **Mint.** Only if the policy's `read_only` flag is false, it mints a control-repository App token with `contents: write`.
4. **Commit.** It publishes one validated plain fast-forward commit that changes `.state/` only.
5. **Project.** It projects state onto tracking issues with a separate, issues-scoped control token.
6. **Launch.** Also only if `read_only` is false, it mints a third control token scoped to `actions: write`. It then launches the planner and worker runs of the committed tasks and the durable operations (publication retries, development PRs, handoffs) that the reconcile report requests. When step 4 published a commit, it also starts a follow-up controller run.

## How a commit is built and checked

`state_commit.py` builds the commit with a private index, so the working tree is never touched and unrelated files cannot ride along. Its parent is the expected `main` tip, and its tree is that tip's tree plus the staged state files. The commit of the `migrate` job (`python -m state_commit --migration`) is the one commit that changes anything outside `.state/`: it also removes the one-shot migrations that ran, the files `migrations/<name>.py` and `tests/test_migration_<name>.py` that the job removed from its checkout (`state.MIGRATION_FILE`). The publisher refuses to remove any other path, and `state.validate_state_diff` accepts outside `.state/` only the removal of exactly the files the job names.

The commit is validated against the trusted parent by `state.validate_state_diff` (the same check is available by hand as `python -m state check-diff`). Publishing is refused unless the reviewed policy has `read_only: false`.

## The task file of a task

The controller commits the whole content of every requested task as one `task` evidence file `.state/evidence/task-<hex>.json` under `.state/evidence/`, in the same commit as the history of the task. A task is launched only once that commit has landed, as one planner or worker run with a plain `workflow_dispatch` whose inputs name the task and nothing more: `contribution_id`, `task_id` (the task's `active_task.dedupe_key`), `revision`, and `task_file`, the evidence id of the task file. The evidence id is derived from the task id, and the file is never changed or removed.

Every reader of the task of a run (the trusted pre-agent steps of the planner and the worker, and the trusted jobs after them) resolves it with `task_file.resolve` before it trusts anything in it. The run passes its inputs as environment variables (`CONTRIBUTION_ID`, `TASK_ID`, `REVISION`, `TASK_FILE`, and `GITHUB_SHA`), never interpolated into a script. The resolver reads the task file at the commit the run runs, so a later edit of state cannot change the content of a task that was launched, and records that commit and the SHA-256 of the file in the resolved task. It refuses inputs that are malformed or whose evidence id is not derived from the task id, a file over its bound or not JSON, a file of another kind or evidence id, a file that holds the fields of a resolved task, and a file whose contribution id, task id, or revision differs from the inputs.

## Moving `main`

State publication never force-pushes, deletes a state file, merges, or uses a ruleset bypass. When an unrelated commit lands and moves the tip of `main`, the publisher:

1. fetches the new tip;
2. rechecks each staged state record against the new tip and defers to a later tick when another writer has already advanced its revision there (records that are new on the tip or have no revision are not compared);
3. rebuilds the commit on the new tip and validates the complete candidate tree;
4. tries again, at most 4 attempts in all (`state_commit.MAX_ATTEMPTS`).

It never repeats a remote effect to obtain a receipt.

## The ruleset

The `protect-main-history` ruleset on the default branch forbids force pushes and deletion and has no bypass actors. Its full declaration is in [Repository Setup]({{ '/operations/setup/' | relative_url }}#bootstrap-resources).

## After the commit

Tracking-issue entries, failure replies, and reactions follow the commit and are repaired by a later tick when one fails. See [Recovery and Retries]({{ '/operations/recovery/' | relative_url }}#repairing-tracking-issue-output).
