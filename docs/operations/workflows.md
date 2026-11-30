---
title: Workflows
parent: Operations
nav_order: 2
permalink: /operations/workflows/
---

# Workflows
{: .no_toc }

<details open markdown="block">
  <summary>Contents</summary>
  {: .text-delta }
1. TOC
{:toc}
</details>

## The workflows

Display names are title case without a prefix.

| Display name | File | Trigger |
|:-------------|:-----|:--------|
| Controller | `controller.yml` | Schedule, pushes to `main` that change trusted code, adding or removing the `upstreaming-request` label, comment events, completed runs of the workflows below, manual dispatch |
| Dispatcher | `dispatcher.md` | Dispatch by the controller |
| Planner | `planner.md` | Native Work queue |
| Worker | `worker.md` | Native Work queue |
| Reproduction Image | `image.yml` | Weekly schedule, pushes and pull requests that change `image/`, manual dispatch |
| Fork Provisioning | `provision.yml` | Dispatch by the controller |
| Development PR | `dev-pr.yml` | Dispatch by the controller |
| Publish Retry | `publish-retry.yml` | Dispatch by the controller |
| Handoff | `handoff.yml` | Dispatch by the controller |
| Agent Validation | `validate.yml` | Pull requests, pushes to `main` that change files outside `.state/`, manual dispatch |
| Website | `website.yml` | Pushes to `main` that change `.state/`, `docs/`, `scripts/generate_doc.py` or `website.yml`, pull requests (including closed ones) that change `docs/`, manual dispatch |

## Concurrency of the agent workflows

Each Planner and Worker run has its own concurrency group (`gh-aw-<workflow>-<run id>`), so runs of these workflows are not serialized: they execute in parallel, bounded by the queue's own limits (16 open Claims and 16 unreleased dispatches in the pool, which `concurrency.coding_workers` in `policy.json` matches) and by the hosted runners. The Dispatcher keeps one group per workflow with `queue: max`, so only one dispatcher run stages and launches at a time, and the Controller keeps one reconcile at a time, the single writer of `.state`.

## Fork writers

Fork Provisioning, Development PR, Handoff and Publish Retry write one contribution fork. Each takes a `fork` input, which the controller fills with the fork named by the record (the repository the operation targets while provisioning has recorded none, and `-` for a publication retry of a record with no fork), and each checks it against the committed state (`fork_writer.py`) before any token is minted. Their concurrency group is `porting-fork-writer-<fork>` with `queue: max` and `cancel-in-progress: false`: the runs of one fork wait for each other in the order they were launched, and a queued run is never cancelled by a later one, while the runs of other forks proceed in parallel. The worker's publish job is not in the group; the exact-head lease and the one task per contribution serialize it with the others.

## What the queue carries

The Dispatcher stages one node per requested task, and one dispatch request for as many Claims and runs as it staged (never more than its dispatch budget, 16, read by `tasks.py` from the dispatcher lock), whose payload is a fixed-size reference (the task identity, the reference to its task file, the resource scope and the effect contract), not the task. The Planner and Worker resolve it in their trusted pre-agent step (`task_file.py resolve`, which prints only the evidence id of the task file) and again in the trusted job after the agent (`queue_result`), and Publish Retry resolves it again from the assignment of the original run. A task file that is missing, or is not the task file of the claim, fails the run in a step of its own that is not a contribution step, so it is a failure of the pipeline and charges nothing to the task. A node queued before task files existed still carries its task inline, with no task file reference. `task_file.py resolve` accepts such a claim as is when it carries the task's `instructions`, and prints `task carried inline` instead of an evidence id. It refuses a claim that carries neither a task file reference nor the task.

## How the controller finds receipts

A run that has a receipt is found through the repository's artifact index (`scripts/artifact_index.sh`), never through a filtered run listing: GitHub's filtered listing (`runs?status=completed&branch=main&event=workflow_dispatch`) lags behind the state of a run by minutes, and a completed provisioning run once uploaded its receipt without showing in it, so the controller collected nothing and launched the same operation again. `scripts/collect_receipts.sh` reads each of the newest 20 indexed runs of a receipt name once (`GET /actions/runs/{id}`, in `scripts/indexed_runs.sh`) and collects the artifact only of a completed run of the expected workflow file, on `main`, started by `workflow_dispatch`, of this repository. The listing of runs that are not completed is kept for the in-flight inventories of provisioning, development PR and handoff runs, and a run found in flight by its artifact is added to them, so the run is in flight or a receipt whichever way the listing lags. The publication collector adds the indexed runs that no listing holds to its inventory the same way. See [Remote operations]({{ '/state-machine/engine/' | relative_url }}#remote-operations).

## Names are load-bearing

`controller.yml` subscribes to completed runs of the Dispatcher, Planner, Worker, Reproduction Image, Fork Provisioning, Development PR, Publish Retry, and Handoff workflows by display name. The plan comment publisher accepts runs whose `GITHUB_WORKFLOW` is Planner or Publish Retry on dispatch, and Controller only when `PORTING_PLAN_RECOVERY=1` is set. Run discovery and dispatch otherwise address workflows by file name.

To rename a workflow:

1. Change its `name:`.
2. Update the `workflow_run` list in `controller.yml`, and the plan comment publisher if the workflow is Planner, Publish Retry, or Controller.
3. Recompile the gh-aw locks from their Markdown sources.
4. Update the tests that pin the display names, `tests/test_workflow_contracts.py` and `tests/test_milestone4_workflows.py`.
5. Update `.github/workflow-owners.json` if the file name changed, and this page.

## Ownership

`.github/workflow-owners.json` lists every top-level file in `.github/workflows/` with exactly one owner and whether it is agentic. A test enforces that every file has one entry, so a workflow cannot be added without a reviewed owner. The file is the one home of the owner descriptions.

- An agentic Markdown workflow is committed with exactly one generated `.lock.yml` file.
- `.github/workflows/shared/` holds imports, not workflows.
- Only trusted workflows may hold a destination credential; see [Credentials]({{ '/security/credentials/' | relative_url }}).

## Generated locks

The dispatcher, planner, and worker locks are exact normalized gh-aw v1.2.2 output. Authored Markdown workflows and their generated locks move together.

| Script | Purpose |
|:-------|:--------|
| `scripts/compile_gh_aw.sh` | Compile the Markdown workflows with the pinned compiler. |
| `scripts/check_gh_aw.sh` | Check that authored and generated workflows agree. |
| `scripts/normalize_gh_aw_locks.py` | Normalize the compiler output. |
