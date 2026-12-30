---
title: Workflows
parent: Operations
nav_order: 2
permalink: /operations/workflows/
---

# Workflows
{: .no_toc }

## The workflows

| Workflow | File | Purpose |
|:--|:--|:--|
| Controller | `controller.yml` | Reconciles state on schedule, relevant events, completed agent runs, and manual dispatch. |
| Planner | `planner.md` | One controller-dispatched planning task. |
| Worker | `worker.md` | One controller-dispatched development task. |
| Reproduction Image | `image.yml` | Builds the riscv64 image weekly and for relevant changes. |
| Agent Validation | `validate.yml` | Validates pull requests and trusted-code pushes. |
| Website | `website.yml` | Builds documentation, status, and previews. |

Planner and Worker runs execute independently; the Controller serializes reconciliation as the sole `.state/` writer. Agent failures are recovered by the controller and do not create separate workflow issues.

## Fork writers

Only two trusted paths write a contribution fork:

- The Controller provisions forks and development branches, manages development PRs and CI, builds `riscv64`, and posts packages. It reads first, writes only absent state, reads back, and uses narrowly scoped destination-App tokens.
- A Worker `push` job publishes its worker's series under an exact-head lease. The controller's `riscv64` write uses the same protection.

See [Remote effects]({{ '/state-machine/engine/' | relative_url }}#remote-effects) and [Fork provisioning]({{ '/state-machine/engine/' | relative_url }}#fork-provisioning).

## Task dispatch and Results

The controller dispatches one Planner or Worker run only after its immutable task file and history are committed on `origin/main`. Dispatch inputs identify the contribution, task, revision, and task-file evidence. Trusted workflow steps resolve that file before an agent or publication job uses it.

The controller reads each run by the run id in its task file, looks for the run of a requested task without one by task id, and collects only their `porting-publication` artifacts. Trusted recovery validates every collected Result against its task before folding it. See [Development]({{ '/state-machine/engine/' | relative_url }}#development).

## Names, ownership, and locks

Workflow display names are load-bearing for controller subscriptions and plan-comment recovery. Renaming one requires updating subscriptions, tests, generated agent locks, ownership metadata when appropriate, and this page.

`.github/workflow-owners.json` assigns exactly one owner to every workflow and marks agentic workflows. Agentic Markdown workflows are committed with their generated lock files. `scripts/compile_gh_aw.sh`, `scripts/check_gh_aw.sh`, and `scripts/normalize_gh_aw_locks.py` build, verify, and normalize those locks. Only trusted workflows may hold destination credentials.
