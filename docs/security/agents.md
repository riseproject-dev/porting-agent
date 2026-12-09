---
title: Agent Isolation
parent: Security Model
nav_order: 2
permalink: /security/agents/
---

# Agent Isolation
{: .no_toc }

Two agentic workflows run models: the planner and the worker. Each has a different amount of isolation, chosen for what it needs to do. None holds a destination credential; trusted jobs verify their results and carry out their effects.

<details open markdown="block">
  <summary>Contents</summary>
  {: .text-delta }
1. TOC
{:toc}
</details>

## Each agent

| Agent | Sandbox | Network | Tools | Credentials |
|:------|:--------|:--------|:------|:------------|
| Planner | None. Operator-approved unsandboxed agent, for research. | Unrestricted | Pi's tools and extensions, with the read-only `github-authenticated` GitHub MCP server and the project graph | Scoped read-only `GITHUB_TOKEN` |
| Worker | None. Operator-approved unsandboxed agent: the strict sandbox cannot reach the host Docker daemon. | Unrestricted | Pi's tools and extensions, with the read-only `github-authenticated` GitHub MCP server, Docker and QEMU, and the optional `gh-act` | None; see below |
| Worker review children | The worker's own process, in the foreground | Inherited from the worker | Pi's `read`, `grep`, `find` and `ls` only | None; the provider and the credential-free environment of the worker |

The reviewers are children of the worker, not a separate agent: the worker launches them as sub-agents of its own process, so they run unsandboxed like it, with read-only tools and no destination credential.

## The MCP servers each agent sees

| Agent | MCP servers |
|:------|:------------|
| Planner | `github-authenticated`, `project-graph` and `safeoutputs` |
| Worker | `github-authenticated` and `safeoutputs` |

`github-authenticated` is the only GitHub server an agent sees: the pinned `github-mcp-server` with `GITHUB_READ_ONLY`, an allow-list of read tools, and the job's scoped read-only `GITHUB_TOKEN`. Both workflows set `tools.github: false`, so gh-aw's default `github` server is not compiled in, and with it go the gateway's `allow-only` integrity guard, the automatic lockdown step and that server's token fallback chain.

The gateway's integrity guard (DIFC) labels an agent from what it reads, and on a public repository it raises the integrity the agent requires to `approved`. The `safeoutputs` server carries no label, so after one read through a guarded server the gateway would deny the agent its own outputs. No agent therefore runs with any labeling guard. This removes no protection the pipeline relies on: the planner and worker treat everything they read as untrusted whichever server it came through, `github-authenticated` already read without a guard, and trusted gates validate every output after the agent (`plan_gate`, `worker_gate` and the worker's push job). A test (`TestNoIntegrityGuardOnAgents`) keeps the default server and every guard policy out of both locks.

## Worker credential separation

The worker runs unsandboxed, so credentials are removed rather than fenced off.

- The Pi extension `extensions/provider-credentials.ts` captures `ANTHROPIC_API_KEY` and `GEMINI_API_KEY`, registers the Anthropic and Google providers, and deletes both variables from `process.env` before any tools are exposed. Pi can authenticate, while bash, Docker, and `gh-act` cannot inherit either key. The extension also keeps the exit code of a session the provider answered: the gh-aw provider extension counts answered requests from Pi's `after_provider_response` event, which the Google transport never fires, so without this it would end every Gemini session with exit code 1. A session with no answered assistant turn, or whose last turn is an error, still exits 1.
- A custom engine wrapper, `pi-scrubbed`, strips and verifies the absence of GitHub, App, destination, Actions, cloud, and SSH credentials before Pi starts. The `gh-act` wrapper unsets them as well.
- Trusted MCP servers keep separately scoped read-only tokens, as separate processes.
- Docker and QEMU, and the optional `gh-act`, receive no repository or destination credential.
- The Docker daemon the worker reproduces on also runs the MCP gateway and its tool servers. `pi-scrubbed` records the containers running when Pi starts and puts a `docker` shim first on the agent's `PATH` that refuses to kill, stop, remove, pause, restart, rename or update any of them, so a broad cleanup by the agent cannot cut it off from the gateway and leave its Result undeliverable. The worker prompt tells it to name its own containers and stop only those.

## The worker's review children

The worker is set up to run `pi-subagents` children in its own Pi process, in the foreground. A foreground child inherits the registered provider and the credential-free environment of the parent, and anything its `bash` runs is a subprocess of the same process; a background child would be a detached runner without either, so the trusted install step turns background launches, workflow scripts and nested subagents off. The pi-subagents configuration, written by that step, also replaces the 30 minute backstop of a foreground child with 40 minutes.

Two builtin agents are overridden in Pi's settings (`engine.config`; `tools` is an array of strings, which the pinned `pi-subagents` validator requires and a test checks). The `reviewer` child inherits the parent's model and has only `read`, `grep`, `find` and `ls`; the same step installs the `rg` and `fd` that `grep` and `find` run, from pinned upstream release binaries (ripgrep 14.1.1, fd 10.2.0) checked against pinned SHA-256 values, so it does not depend on the runner image. The `worker` child keeps the parent's model and tools, without `contact_supervisor`, which has nobody to answer in a run with no user.

## The push of a worker run

The worker commits its patch in its own checkout of the fork and delivers the commits as a git bundle (`porting-out/series.bundle`), with the same series as an mbox for its reviewers, a proposal that names the head, and its report. It holds no credential and pushes nothing itself.

A separate `push` job of the same worker run pushes those commits. It needs the `safe_outputs` job, so it starts only after the agent job has ended, and it runs on a fresh runner where no agent process runs. It verifies the Result of the run, then, without any token, checks the proposal against the trusted task and record, refuses to push while the policy is `read_only`, runs the final check before a fork write against the branch head it reads (`lifecycle.publication_check`: the generation, revision, task, head and pause of the record), confirms the fork's identity, unbundles the commits into a fresh bare repository and checks that the head descends from the start of the series and from the approved base. Only then does it mint a token of the `riseproject-upstreaming` App for exactly that one fork (`repositories:` names it), with `contents: write`, plus `workflows: write` only when a commit of the series creates, changes or deletes a file under `.github/workflows/`. It pushes the exact commits with `--force-with-lease` on the head the task started from and reads the branch back.

The checks of the content run after the push, without a token, on the pushed commits: the worker gate (the shape of the [review loop]({{ '/pipeline/development/' | relative_url }}#the-review-loop), the reviewer launches in the agent log that bear out its rounds, no open P0 finding, the riscv64 reproduction, the commit rules, the series requirements, the attribution trailers), the commits the reviewed mbox names are the pushed ones, the claimed files are the pushed delta, and the admitted scope and the safety rules of the series (`publisher.validate_update`). A failed check does not undo the push: it only decides that the controller does not accept the pushed head and returns the contribution to repair from it. The controller reads the branch head itself before it accepts any Result.

**Accepted risk.** The owner accepts that a prompt-injected worker can push arbitrary content to one fork: any commits, including content that the checks after the push then reject, since the push has already happened by the time they run. Each fork is a throwaway repository of the `riseproject-upstreaming` organization. In upstream review the pushed branch is `riscv64`, the head of a live upstream pull request, so arbitrary content can appear on that upstream pull request until a human notices it; the controller then refuses the head, but it stays on the pull request until it is replaced. No upstream pull request is opened without a human: the submission package is posted only after `/upstreaming submit-upstream`, and the human opens the upstream pull request under their own identity.

What bounds it:

- The token is minted per run, for exactly one fork, with `contents: write` only, and `workflows: write` only when the commits touch workflow files.
- The model never holds the token: it is minted in a separate job after the agent job ended, on a fresh runner, and the App private key is never present on the runner where the agent runs.
- The token cannot reach the control repository or any upstream repository: it is an installation token of the `riseproject-upstreaming` App's installation on the `riseproject-upstreaming` organization (`owner:`), restricted by `repositories:` to the one fork. An installation token covers only repositories of its own installation's owner, and the control repository (`riseproject-dev`) and every upstream belong to other owners.
- The forks' organization holds no secrets that fork CI can read, so a workflow a push adds or changes finds nothing to take. The pipeline does not verify this organization setting; see [Credentials]({{ '/security/credentials/' | relative_url }}#what-the-forks-organization-must-not-hold).
- The lease on the head the task started from makes a push fail rather than overwrite a branch that moved. Nothing else serializes the push job with the other writers of the fork.

**Why the token is not handed to the agent.** An installation token lasts one hour, while a worker run lasts up to 330 minutes, so a token minted before the agent would expire before most pushes. Minting it inside the agent job instead would put the App private key on the runner where the unsandboxed agent runs, which can read anything on that runner; the key could then mint tokens for every fork of the organization. Minting in a separate job after the agent keeps the key, and every token, off the agent's runner.

After the push the same job posts the summary of the review loop on the pushed commit with the push token, once. After a push whose checks passed, of a task that carried review feedback, it mints a second token for that fork with pull-request write access only, and with it answers the addressed feedback and resolves its inline threads (`review_response`). This step is best effort: if it fails, the push still stands. When the task asks for a CI rerun instead of a push, the job mints a token for the verified fork with Actions write access only, and with it reruns the failed jobs on the exact head (`ci_rerun`). None of these tokens reaches the model.

## What an agent is given

The planner and the worker read the task a trusted pre-agent step resolved with `python3 task_file.py resolve` (`/tmp/gh-aw/agent/task.json`). The step reads the task file the controller committed to the control repository at the commit the run runs, and checks its kind, its evidence id, and its contribution id, task id and revision against the dispatch inputs, which reach it as environment variables and are never interpolated into a script. The history the task names, and for the worker the plan, are fetched and checked by digest. The task and everything it names is data: the model reads it, and nothing in it widens the allowed paths, the allowed operations, or where and what is pushed.

An agent finishes in one of two ways: it uploads `porting-out` with one `upload_artifact` call (`{"path": "porting-out"}`, an artifact named `porting-out`), or it stages `report_incomplete` and uploads nothing. The trusted job after it (the planner's `record`, the worker's `publish`) runs only when the safe outputs succeeded and reported exactly one upload. It resolves the Result with `python -m run_result`, which requires exactly one unexpired artifact named exactly `porting-out` of this run at attempt 1, downloads it by id, and verifies its SHA-256 digest from the Actions API. The content of the artifact is still the agent's and untrusted: `plan_gate`, `worker_gate` and the `fork_publish` preflight check it again.

## Known gaps

The accepted risks of the unsandboxed agents, of the push of a worker run, and that the worker reports its own review loop, are listed under [Accepted risks and open gaps]({{ '/security/' | relative_url }}#accepted-risks-and-open-gaps). The worker's `::stop-commands::` pair covers only its own pre-agent step and post-step, so it protects nothing in the agent step.
