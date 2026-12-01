---
title: Agent Isolation
parent: Security Model
nav_order: 2
permalink: /security/agents/
---

# Agent Isolation
{: .no_toc }

Three agentic workflows run models: the dispatcher, the planner, and the worker. Each has a different amount of isolation, chosen for what it needs to do. None holds a destination credential; trusted jobs verify and publish their results.

<details open markdown="block">
  <summary>Contents</summary>
  {: .text-delta }
1. TOC
{:toc}
</details>

## Each agent

| Agent | Sandbox | Network | Tools | Credentials |
|:------|:--------|:--------|:------|:------------|
| Dispatcher | gh-aw strict sandbox | None allowed | No shell, no file writes, no web access, no extension. The one locked-down agent. | Queue token for the Policy reinstall, in a trusted step |
| Planner | None. Operator-approved unsandboxed agent, for research. | Unrestricted | Pi's tools and extensions, with the read-only `github-authenticated` GitHub MCP server and the project graph | Scoped read-only `GITHUB_TOKEN` |
| Worker | None. Operator-approved unsandboxed agent: the strict sandbox cannot reach the host Docker daemon. | Unrestricted | Pi's tools and extensions, with the read-only `github-authenticated` GitHub MCP server, Docker and QEMU, and the optional `gh-act` | None; see below |
| Worker review children | The worker's own process, in the foreground | Inherited from the worker | Pi's `read`, `grep`, `find` and `ls` only | None; the provider and the credential-free environment of the worker |

The reviewers are children of the worker, not a separate agent: the worker launches them as sub-agents of its own process, so they run unsandboxed like it, with read-only tools and no destination credential.

## The MCP servers each agent sees

| Agent | MCP servers |
|:------|:------------|
| Dispatcher | `work-queue` (dispatcher role) and `safeoutputs` |
| Planner | `github-authenticated`, `project-graph`, `work-queue` (worker role) and `safeoutputs` |
| Worker | `github-authenticated`, `work-queue` (worker role) and `safeoutputs` |

`github-authenticated` is the only GitHub server an agent sees: the pinned `github-mcp-server` with `GITHUB_READ_ONLY`, an allow-list of read tools, and the job's scoped read-only `GITHUB_TOKEN`. Each of the three workflows sets `tools.github: false`, so gh-aw's default `github` server is not compiled in, and with it go the gateway's `allow-only` integrity guard, the automatic lockdown step and that server's token fallback chain.

The gateway's integrity guard (DIFC) labels an agent from what it reads, and on a public repository it raises the integrity the agent requires to `approved`. The `work-queue` and `safeoutputs` servers carry no label, so after one read through a guarded server the gateway denied the agent its own `work_queue_claim_finish`, and the run could not complete its claim. No agent therefore runs with any labeling guard. This removes no protection the pipeline relies on: the planner and worker treat everything they read as untrusted whichever server it came through, `github-authenticated` already read without a guard, and trusted gates validate every output after the agent (the queue intent check, `plan_gate`, `worker_gate` and the publish jobs). A test (`TestNoIntegrityGuardOnAgents`) keeps the default server and every guard policy out of the three locks.

## Worker credential separation

The worker runs unsandboxed, so credentials are removed rather than fenced off.

- A hash-pinned gh-aw Pi provider patch (`scripts/pi_provider_credential.py`) captures `ANTHROPIC_API_KEY` into the registered provider configuration and deletes it from `process.env` before any tools are exposed. Pi can authenticate, while bash, Docker, and `gh-act` cannot inherit the key.
- A custom engine wrapper, `pi-scrubbed`, strips and verifies the absence of GitHub, App, destination, Actions, cloud, and SSH credentials before Pi starts. The `gh-act` wrapper unsets them as well.
- Trusted MCP servers keep separately scoped read-only tokens, as separate processes.
- Docker and QEMU, and the optional `gh-act`, receive no repository or destination credential.
- The Docker daemon the worker reproduces on also runs the MCP gateway and its tool servers. `pi-scrubbed` records the containers running when Pi starts and puts a `docker` shim first on the agent's `PATH` that refuses to kill, stop, remove, pause, restart, rename or update any of them, so a broad cleanup by the agent cannot cut it off from the gateway and leave its Result undeliverable. The worker prompt tells it to name its own containers and stop only those.

## The worker's review children

The worker is set up to run `pi-subagents` children in its own Pi process, in the foreground. A foreground child inherits the registered provider and the credential-free environment of the parent, and anything its `bash` runs is a subprocess of the same process; a background child would be a detached runner without either, so the trusted install step turns background launches, workflow scripts and nested subagents off. The pi-subagents configuration, written by that step, also replaces the 30 minute backstop of a foreground child with 40 minutes.

Two builtin agents are overridden in Pi's settings (`engine.config`; `tools` is an array of strings, which the pinned `pi-subagents` validator requires and a test checks). The `reviewer` child inherits the parent's model and has only `read`, `grep`, `find` and `ls`; the same step installs the `rg` and `fd` that `grep` and `find` run, from pinned upstream release binaries (ripgrep 14.1.1, fd 10.2.0) checked against pinned SHA-256 values, so it does not depend on the runner image. The `worker` child keeps the parent's model and tools, without `contact_supervisor`, which has nobody to answer in a run with no user.

A separate trusted publish job, never the model, reconstructs and publishes a verified proposal with a token narrowed to one fork, after the worker gate checked that the patch's [review loop]({{ '/pipeline/development/' | relative_url }}#the-review-loop) left no P0 finding open. The same job posts the summary of the loop on the pushed commit with that token, once.

After a confirmed push of a task that carried review feedback, the same job mints a second token for that fork with pull-request write access only. With it, the job answers the addressed feedback and resolves its inline threads (`review_response`). This step is best effort: if it fails, the publication still stands. When the task asks for a CI rerun instead of a push, the job mints a token for the verified fork with Actions write access only, and with it reruns the failed jobs on the exact head (`ci_rerun`). None of these tokens reaches the model.

## What an agent is given

The planner and the worker read the task a trusted pre-agent step resolved from the task file the controller committed to the control repository (`/tmp/gh-aw/agent/task.json`), after the step checked its SHA-256 and the task identity of the claim. The history the task names, and for the worker the plan, are fetched and checked by digest in the same way. The task and everything it names is data: the model reads it, and nothing in it widens the allowed paths, the allowed operations, or where and what is pushed. Neither model reads the work queue; each only finishes its own claim (`work_queue_claim_finish`). The dispatcher has no task file: a trusted preparation step stages the plan (`/tmp/gh-aw/agent/porting-plan.json`) from the committed `.state/`, and its model reads that plan and the queue (`work_queue_read`) and explains the staged request, without submitting or dispatching anything itself.

## Known gaps

The accepted risks of the unsandboxed agents, and that the worker reports its own review loop, are listed under [Accepted risks and open gaps]({{ '/security/' | relative_url }}#accepted-risks-and-open-gaps). The worker's `::stop-commands::` pair covers only its own pre-agent step and post-step, so it protects nothing in the agent step.
