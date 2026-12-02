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
| Planner | `planner.md` | Dispatch by the controller, one run per planning task |
| Worker | `worker.md` | Dispatch by the controller, one run per development task |
| Reproduction Image | `image.yml` | Weekly schedule, pushes and pull requests that change `image/`, manual dispatch |
| Development PR | `dev-pr.yml` | Dispatch by the controller |
| Handoff | `handoff.yml` | Dispatch by the controller |
| Agent Validation | `validate.yml` | Pull requests, pushes to `main` that change files outside `.state/`, manual dispatch |
| Website | `website.yml` | Pushes to `main` that change `.state/`, `docs/`, `scripts/generate_doc.py` or `website.yml`, pull requests (including closed ones) that change `docs/`, manual dispatch |

## Concurrency of the agent workflows

Each Planner and Worker run has its own concurrency group (`gh-aw-<workflow>-<run id>`), so runs of these workflows are not serialized: they execute in parallel, bounded by the hosted runners and by the controller's cap of `concurrency.coding_workers` in `policy.json` (16) planner and worker runs in flight. The Controller keeps one reconcile at a time, the single writer of `.state`.

## Fork writers

Development PR and Handoff write one contribution fork. Each takes a `fork` input, which the controller fills with the fork named by the record, and each checks it against the committed state (`fork_writer.py`) before any token is minted. Their concurrency group is `porting-fork-writer-<fork>` with `queue: max` and `cancel-in-progress: false`: the runs of one fork wait for each other in the order they were launched, and a queued run is never cancelled by a later one, while the runs of other forks proceed in parallel. The `push` job of a worker run, which pushes the worker's commits to its fork, is not in the group: its push carries a lease on the head the task started from, so a write that lands first makes the push fail rather than be overwritten, and one task per contribution keeps two worker runs off the same branch.

The Controller writes a fork too, once: its reconcile step creates the fork and the development branch of a request before its planning, in Python (`provisioning.run`, with tokens it mints itself in `app_token.py`), for one request per run. It is not in the group either: the one reconcile at a time is its serialization, and no other writer has a fork that the record does not name yet. See [Fork provisioning]({{ '/state-machine/engine/' | relative_url }}#fork-provisioning).

## How a task is launched

The controller launches one Planner or Worker run per task with a plain `workflow_dispatch`, after the state commit that records the task file and the launch (`active_task.launched_at`). The step "Launch the planner and worker runs of the committed tasks" in `controller.yml` reads `task_launches` from `report.json` and runs only when that commit succeeded; a failed launch of one task does not stop the others. The dispatch inputs name the task and nothing more: `contribution_id`, `task_id` (the task's `active_task.dedupe_key`), `revision`, and `task_file`, the evidence id of the committed task file `.state/evidence/task-<hex>.json`. Each run takes its `task_id` input as its `run-name`, so the controller finds the run of a task by its display title in the listing of the newest 100 runs of each of `planner.lock.yml` and `worker.lock.yml` (`collect.task_runs`).

The Planner and Worker resolve their task in a trusted pre-agent step (`python3 task_file.py resolve`, which prints only the evidence id of the task file) and again in the trusted job after the agent (`python -m run_result`). The inputs reach both as environment variables (`CONTRIBUTION_ID`, `TASK_ID`, `REVISION`, `TASK_FILE`, and `GITHUB_SHA`), never interpolated into a script. A task file that is missing, or is not the task file the inputs name, fails the run in a step of its own that is not a contribution step, so it is a failure of the pipeline and charges nothing to the task.

## How the controller finds receipts

A run that has a receipt is found through the repository's artifact index (`scripts/artifact_index.sh`), never through a filtered run listing: GitHub's filtered listing (`runs?status=completed&branch=main&event=workflow_dispatch`) lags behind the state of a run by minutes, and a completed run can have uploaded its receipt without showing in it, in which case a collector that read the listing would collect nothing and launch the same operation again. `scripts/collect_receipts.sh` reads each of the newest 20 indexed runs of a receipt name once (`GET /actions/runs/{id}`, in `scripts/indexed_runs.sh`) and collects the artifact only of a completed run of the expected workflow file, on `main`, started by `workflow_dispatch`, of this repository. The listing of runs that are not completed is kept for the in-flight inventories of development PR and handoff runs, and a run found in flight by its artifact is added to them, so the run is in flight or a receipt whichever way the listing lags. The collector of planner and worker Results (the `porting-publication` artifacts) adds the indexed runs that no listing holds to its inventory the same way. See [Remote operations]({{ '/state-machine/engine/' | relative_url }}#remote-operations).

## Names are load-bearing

`controller.yml` subscribes to completed runs of the Planner, Worker, Reproduction Image, Development PR, and Handoff workflows by display name. The plan comment publisher accepts runs whose `GITHUB_WORKFLOW` is Planner on dispatch, and Controller only when `PORTING_PLAN_RECOVERY=1` is set. Run discovery and dispatch otherwise address workflows by file name.

To rename a workflow:

1. Change its `name:`.
2. Update the `workflow_run` list in `controller.yml`, and the plan comment publisher if the workflow is Planner or Controller.
3. Recompile the gh-aw locks from their Markdown sources.
4. Update the tests that pin the display names, `tests/test_workflow_contracts.py` and `tests/test_milestone4_workflows.py`.
5. Update `.github/workflow-owners.json` if the file name changed, and this page.

## Ownership

`.github/workflow-owners.json` lists every top-level file in `.github/workflows/` with exactly one owner and whether it is agentic. A test enforces that every file has one entry, so a workflow cannot be added without a reviewed owner. The file is the one home of the owner descriptions.

- An agentic Markdown workflow is committed with exactly one generated `.lock.yml` file.
- Only trusted workflows may hold a destination credential; see [Credentials]({{ '/security/credentials/' | relative_url }}).

## Generated locks

The planner and worker locks are exact normalized gh-aw v1.2.2 output. Authored Markdown workflows and their generated locks move together.

| Script | Purpose |
|:-------|:--------|
| `scripts/compile_gh_aw.sh` | Compile the Markdown workflows with the pinned compiler. |
| `scripts/check_gh_aw.sh` | Check that the planner and worker locks are current. |
| `scripts/normalize_gh_aw_locks.py` | Normalize the compiler output. |
