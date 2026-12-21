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
| Controller | `controller.yml` | Schedule, pushes to `main` that change trusted code, adding or removing the `upstreaming-request` label, comment events, completed runs of the Planner, Worker and Reproduction Image workflows, manual dispatch |
| Planner | `planner.md` | Dispatch by the controller, one run per planning task |
| Worker | `worker.md` | Dispatch by the controller, one run per development task |
| Reproduction Image | `image.yml` | Weekly schedule, pushes and pull requests that change `image/`, manual dispatch |
| Agent Validation | `validate.yml` | Pull requests, pushes to `main` that change files outside `.state/`, manual dispatch |
| Website | `website.yml` | Pushes to `main` that change `.state/`, `docs/`, `scripts/generate_doc.py` or `website.yml`, pull requests (including closed ones) that change `docs/`, manual dispatch |

## Concurrency of the agent workflows

Each Planner and Worker run has its own concurrency group (`gh-aw-<workflow>-<run id>`), so runs of these workflows are not serialized: they execute in parallel, bounded by the hosted runners and by the controller's cap of `concurrency.coding_workers` in `policy.yaml` (16) planner and worker runs in flight. The Controller keeps one reconcile at a time, the single writer of `.state`.

Planner and Worker failures are inputs to the controller's task recovery. Their safe-output configuration disables gh-aw failure issues, so a failed task does not create a separate `agentic-workflows` issue in the control repository.

## Fork writers

Two writers write a contribution fork, and no workflow exists for any other write.

The Controller makes every remote effect of the pipeline but the push of a patch, in the Python code of its reconcile step and with tokens of the fork organization's App that it mints itself (`app_token.py`), each for the one fork and just before the call that needs it: it creates the fork and the development branch of a request before its planning (`provisioning.run`, one request per run), opens the development pull request of a pushed head, starts or reruns CI on a head, writes the upstream branch `riscv64` under an exact-head lease, and posts the submission package on the tracking issue (`effects.run`). Each effect reads first, writes only what is absent, and reads back. The one reconcile at a time (the concurrency group `porting-agent-controller`) is its serialization. See [Remote effects]({{ '/state-machine/engine/' | relative_url }}#remote-effects) and [Fork provisioning]({{ '/state-machine/engine/' | relative_url }}#fork-provisioning).

The `push` job of a worker run pushes the worker's commits to its fork. It is in no concurrency group of the fork: its push carries a lease on the head the task started from, so a write that lands first makes the push fail rather than be overwritten, and one task per contribution keeps two worker runs off the same branch. The controller's write of `riscv64` carries a lease on the head it read in the same way.

## How a task is launched

The controller launches one Planner or Worker run per task with a plain `workflow_dispatch`, after the state commit that records the task file and the launch (`active_task.launched_at`). The step "Launch the planner and worker runs of the committed tasks" in `controller.yml` reads `task_launches` from `report.json` (`launch.launch_all`) and runs only when that commit succeeded; a failed launch of one task does not stop the others. The dispatch inputs name the task and nothing more: `contribution_id`, `task_id` (the task's `active_task.dedupe_key`), `revision`, and `task_file`, the evidence id of the committed task file `.state/evidence/task-<hex>.json`. Each run takes its `task_id` input as its `run-name`, so the controller finds the run of a task by its display title in the listing of the newest 100 runs of each of `planner.lock.yml` and `worker.lock.yml` (`collect.task_runs`). The step runs `python -m controller.steps.launch launch`, which calls the workflow dispatch API at version `2026-03-10`; the API answers with the id of the run it created (`workflow_run_id`), and `controller/steps/launch.py` writes it into the checkout as `run_id` of its task file (`.state/evidence/task-<hex>.json`). The step "Record the run ids of the launched runs in the state" publishes those files as a second state commit, the same way as the reconcile commit (the identity of the App, its token on the remote, `python -m state_commit`), also when a launch failed, so the task file of every launched task names its planner or worker run. A run id that this step fails to publish is recorded by the next tick that lists the run (`reconcile.listed_run_ids`). `state_commit` publishes nothing when the records change nothing on the tip of `main`, so a tick whose launches answered no run id pushes no empty commit.

The Planner and Worker resolve their task in a trusted pre-agent step (`python3 task_file.py resolve`, which prints only the evidence id of the task file) and again in the trusted job after the agent (`python -m run_result`). The inputs reach both as environment variables (`CONTRIBUTION_ID`, `TASK_ID`, `REVISION`, `TASK_FILE`, and `GITHUB_SHA`), never interpolated into a script. A task file that is missing, or is not the task file the inputs name, fails the run in a step of its own that is not a contribution step, so it is a failure of the pipeline and charges nothing to the task.

## How the controller finds Results

The Result of a planner or worker run is its `porting-publication` artifact. The tick collects it itself (`controller/inventory.py`): it downloads each artifact no record holds yet, unpacks every file by its base name, and runs the trusted planning and worker recoveries on it, all in Python. The controller finds the runs that have one through the repository's artifact index (`inventory.artifact_index`), not only through the run listings: GitHub's listings lag behind the state of a run by minutes, and a completed run can have uploaded its artifact without showing in them. The collector keeps the listing of the newest 100 runs of each of the two workflows as its inventory and adds every indexed run that no listing holds, after one direct read of the run (`GET /actions/runs/{id}`, in `inventory.indexed_runs`, at most 20 runs, newest first) shows it to be a run of the planner or worker lock of this repository. No other artifact is collected: the controller makes the other remote effects itself and reads each back in the same run. See [Development]({{ '/state-machine/engine/' | relative_url }}#development).

## Names are load-bearing

`controller.yml` subscribes to completed runs of the Planner, Worker, and Reproduction Image workflows by display name. The plan comment publisher accepts runs whose `GITHUB_WORKFLOW` is Planner on dispatch, and Controller only when `PORTING_PLAN_RECOVERY=1` is set. Run discovery and dispatch otherwise address workflows by file name.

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

The planner and worker locks are exact normalized gh-aw v1.4.12 output. Authored Markdown workflows and their generated locks move together.

| Script | Purpose |
|:-------|:--------|
| `scripts/compile_gh_aw.sh` | Compile the Markdown workflows with the pinned compiler. |
| `scripts/check_gh_aw.sh` | Check that the planner and worker locks are current. |
| `scripts/normalize_gh_aw_locks.py` | Normalize the compiler output. |
