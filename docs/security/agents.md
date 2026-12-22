---
title: Agent Isolation
parent: Security Model
nav_order: 2
permalink: /security/agents/
---

# Agent Isolation
{: .no_toc }

The planner and worker run Pi inside the standard AWF sandbox, with web research handled outside it by MCP. None holds a destination credential; trusted jobs verify their results and carry out their effects.

<details open markdown="block">
  <summary>Contents</summary>
  {: .text-delta }
1. TOC
{:toc}
</details>

## Each agent

| Agent | Sandbox | Network | Tools | Credentials |
|:------|:--------|:--------|:------|:------------|
| Planner | AWF | Direct access restricted to infrastructure and package ecosystems; arbitrary web research through MCP | Pi, research MCP, read-only GitHub MCP and project graph | No provider key: the API proxy mints Gemini tokens by workload identity federation; GitHub token in MCP server |
| Worker | AWF | Same policy as planner | Pi, research MCP and read-only GitHub MCP | Same separation; no destination credential |
| Worker review children | Foreground sessions inside AWF | Inherited | Read, grep, find and ls | Parent's gateway model, not its upstream token |

Both workflows use `sandbox.agent: awf`. Their direct-network allowlist includes `defaults`, Python, Go, Rust, Node, Java, containers, Linux distributions and GitHub. There is no custom firewall patch or wildcard allowance. Docker is the [isolated build daemon](#the-build-daemon), never the runner's. Web access through MCP is not a confidentiality boundary: an agent can send agent-readable data to arbitrary destinations.

## The MCP servers each agent sees

| Agent | MCP servers |
|:------|:------------|
| Planner | `pi-web-access`, `github-authenticated`, `project-graph` and `safeoutputs` |
| Worker | `pi-web-access`, `github-authenticated` and `safeoutputs` |

The gateway runs `npx -y pi-web-access@0.48.0` as a required MCP server, in Docker Hub's `node:lts-alpine` image pinned by digest and pulled through `mirror.gcr.io` for the same reason as the build daemon image, exposing `web_search`, `fetch_content`, `get_search_content` and `source_check`. It performs HTTP/HTTPS research outside the agent sandbox. `scripts/dependencies/sync.py` checks and updates this MCP package pin and the Pi extension pin in both workflows. Pi installs only `pi-subagents`; the `researcher` and `evidence-auditor` overrides select `mcp:pi-web-access` and the read-only research servers instead of loading a web extension in the agent.

`github-authenticated` is the only GitHub server an agent sees: the pinned `github-mcp-server` with `GITHUB_READ_ONLY`, an allow-list of read tools, and the job's scoped read-only `GITHUB_TOKEN`. Both workflows set `tools.github: false`, so gh-aw's default `github` server is not compiled in, and with it go the gateway's `allow-only` integrity guard, the automatic lockdown step and that server's token fallback chain.

The gateway's integrity guard (DIFC) labels an agent from what it reads, and on a public repository it raises the integrity the agent requires to `approved`. The `safeoutputs` server carries no label, so after one read through a guarded server the gateway would deny the agent its own outputs. No agent therefore runs with any labeling guard. This removes no protection the pipeline relies on: the planner and worker treat everything they read as untrusted whichever server it came through, `github-authenticated` already read without a guard, and trusted gates validate every output after the agent (`plan_gate`, `worker_gate` and the worker's push job). A test (`TestNoIntegrityGuardOnAgents`) keeps the default server and every guard policy out of both locks.

## Provider credentials

No run holds a model provider key. Both workflows set `engine.auth` to `github-oidc` with provider `gcp`, and the agent job has `id-token: write`. AWF's managed API proxy requests the job's GitHub OIDC token, exchanges it at `sts.googleapis.com` through the workload identity provider `projects/642502220535/locations/global/workloadIdentityPools/github-actions/providers/porting-agent`, impersonates the service account `rise-porting-agent@rise-porting-agent.iam.gserviceaccount.com` of the project `rise-porting-agent` through `iamcredentials.googleapis.com`, and sends the short-lived access token, of scope `cloud-platform`, to Vertex AI as a bearer token. The proxy is exempt from the agent's egress allowlist, so these hosts are not in it. gh-aw configures Pi's `aw-gateway` provider with a placeholder, and the AWF command excludes `ACTIONS_ID_TOKEN_REQUEST_TOKEN` and `ACTIONS_ID_TOKEN_REQUEST_URL` from the agent container, so the agent can neither read a Google token nor request an OIDC token. There is no in-process credential extension or custom Pi wrapper.

The provider accepts only tokens whose `repository` is `riseproject-dev/porting-agent` and whose `job_workflow_ref` is `planner.lock.yml` or `worker.lock.yml` on `refs/heads/main`, and only that repository may impersonate the service account (`roles/iam.workloadIdentityUser`). These identifiers are not secret: what binds the credential is that condition. A test checks the `engine.auth` of both workflows and that no lock names `secrets.GEMINI_API_KEY`.

`engine.env.GEMINI_API_BASE_URL` is `https://aiplatform.googleapis.com/v1/projects/rise-porting-agent/locations/global/publishers/google`. The compiler passes the host `aiplatform.googleapis.com` and the path `/v1/projects/rise-porting-agent/locations/global/publishers/google` to the proxy's Gemini endpoint, and Pi's Google transport sends `/models/<model>:streamGenerateContent` paths, so each request reaches the Vertex AI model of the project. The proxy requests a `cloud-platform` token, which Vertex AI accepts and the Gemini API (`generativelanguage.googleapis.com`) refuses.

MCP authentication and the fresh-runner publication jobs are unchanged. The residual writable-tool-directory risk is recorded in [Known Gaps]({{ '/state-machine/known-gaps/' | relative_url }}).

## The build daemon

The planner and worker agents run Docker, for example the [reproduction image]({{ '/operations/reproduction-image/' | relative_url }}) under QEMU, on a build daemon of their own, never on the runner's. AWF masks the runner's socket in the agent container. `scripts/build_daemon.sh`, a trusted pre-agent step, starts rootless Docker (`docker:29.10.2-dind-rootless`, pinned by digest and pulled through `mirror.gcr.io`, Google's mirror of Docker Hub, since Docker Hub limits anonymous pulls per address) in its own container on the runner:

- **Identity.** The container is not privileged and holds no capability, no host socket and no credential. It runs as the runner's uid, which rootlesskit maps to root in the daemon's user namespace. Root in a container of the daemon is therefore the runner user on the host, and an escape from one lands as that unprivileged user inside the daemon's container. Rootless Docker needs seccomp unconfined on that container, `/dev/net/tun` and `/dev/fuse`, and a user namespace, which Ubuntu allows only to an AppArmor profile that permits it: the container runs under `porting-buildd`, a profile loaded by the same step, unconfined but allowed `userns`, so the restriction stays on for every other process of the runner.
- **Files.** The container shares only the checkout of the contribution (`./fork`), at the same absolute path, and `/tmp/gh-aw/buildd`, where the daemon listens. A build in the riscv64 image mounts the checkout and, run as `--user 0:0`, writes it as the runner user. No other path of the agent container is visible to the daemon.
- **Network.** The daemon first pulls the reproduction image in a short-lived container on the default bridge, with no credential, then runs on the same storage, with a fresh runtime directory, on an internal network with no route out (`porting-buildd-park`). AWF attaches it to its own internal network (`--topology-attach porting-buildd`, next to gh-aw's MCP gateway `awmg-mcpg`, because the command-line list replaces the generated one), whose only egress is Squid. The daemon's pulls, the containers it runs and their builds reach only the same allowlist as the agent. The client configuration sets Squid as the proxy of every container for compatibility; the network is what confines egress.
- **Client.** `sandbox.agent.args` sets `DOCKER_HOST` and `DOCKER_CONFIG` with AWF's `-e`, in the agent container only. AWF's own process and every other step keep the runner's daemon, so plain `docker` and `gh act` in the agent reach the build daemon.
- **Bounds.** The daemon's container is bounded to 12 GiB of memory and 8192 processes. A rootless daemon without systemd has no cgroup delegation, so the limits a build passes to `docker run` are not enforced; the container's bounds hold for all of them.
- **Lifetime.** A post-step removes the daemon and its network. Until then a container the agent left running can still change the checkout, which no later step of the agent job reads.

gh-aw warns (`CTR-004`) that `sandbox.agent.args` can change the trusted execution boundary. A test pins the arguments, checks that the generated list still names only `awmg-mcpg` and that network isolation is on, and keeps `--enable-dind` out of both locks. The relaxed confinement of the daemon's container is recorded in [Known Gaps]({{ '/state-machine/known-gaps/' | relative_url }}#the-build-daemon-runs-with-seccomp-and-apparmor-unconfined).

## The worker's review children

The worker is set up to run `pi-subagents` children in its own Pi process, in the foreground. Foreground children inherit the parent's gateway model and sandbox environment. The setup step keeps background launches, workflow scripts and nested subagents disabled. The pi-subagents configuration, written by that step, also replaces the 30 minute backstop of a foreground child with 40 minutes.

Two review-loop agents, in addition to the research agents above, are overridden in Pi's settings (`engine.config`; `tools` is an array of strings, which the pinned `pi-subagents` validator requires and a test checks). The `reviewer` child inherits the parent's model and has only `read`, `grep`, `find` and `ls`; the same step installs the `rg` and `fd` that `grep` and `find` run, from pinned upstream release binaries (ripgrep 14.1.1, fd 10.2.0) checked against pinned SHA-256 values, so it does not depend on the runner image. The `worker` child keeps the parent's model and tools, without `contact_supervisor`, which has nobody to answer in a run with no user.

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

**Why the token is not handed to the agent.** An installation token lasts one hour, while a worker run lasts up to 330 minutes, so a token minted before the agent would expire before most pushes. Minting it inside the agent job would unnecessarily put the App private key on the agent's runner; that key can mint tokens for every fork of the organization. Minting in a separate job after the agent keeps the key, and every token, off the agent's runner.

After the push the same job posts the summary of the review loop on the pushed commit with the push token, once. After a push whose checks passed, of a task that carried review feedback, or for a Result that only answers the questions its task carried, it mints a second token for that fork with pull-request write access only, and with it answers the addressed feedback and, after a push, resolves its inline threads (`review_response`). This step is best effort: if it fails, the push still stands. When the task asks for a CI rerun instead of a push, the job mints a token for the verified fork with Actions write access only, and with it reruns the failed jobs on the exact head (`ci_rerun`). None of these tokens reaches the model.

## What an agent is given

The planner and the worker read the task a trusted pre-agent step resolved with `python3 -m scripts.task_file resolve` (`/tmp/gh-aw/agent/task.json`). The step reads the task file the controller committed to the control repository at the commit the run runs, and checks its kind, its evidence id, and its contribution id, task id and revision against the dispatch inputs, which reach it as environment variables and are never interpolated into a script. The history the task names, and for the worker the plan, are fetched and checked by digest. The task and everything it names is data: the model reads it, and nothing in it widens the allowed paths, the allowed operations, or where and what is pushed.

An agent finishes in one of two ways: it uploads `porting-out` with one `upload_artifact` call (`{"path": "porting-out"}`, an artifact named `porting-out`), or it stages `report_incomplete` and uploads nothing. The trusted job after it (the planner's `record`, the worker's `publish`) runs only when the safe outputs succeeded and reported exactly one upload. It resolves the Result with `python -m scripts.run_result`, which requires exactly one unexpired artifact named exactly `porting-out` of this run at attempt 1, downloads it by id, and verifies its SHA-256 digest from the Actions API. The content of the artifact is still the agent's and untrusted: `plan_gate`, `worker_gate` and the `fork_publish` preflight check it again.

## Credentials in the agent's output

AWF reads the agent container's stdout and stderr, which carry every tool result Pi prints, and masks two shapes in the job log: GitHub tokens (`ghp_`, `gho_`, `ghu_`, `ghs_`, `ghr_`, `github_pat_`) and JWTs. A GitHub token also stops the agent container, and the run fails with exit code 143 after the line `Suspected credential disclosure detected in agent output; stopping the agent container`. A JWT is masked and the run goes on: both workflows set `AWF_JWT_MASK_ONLY: "1"` in `engine.env`, because public pull request comments hold JWTs that are no credential (the signed links of a review bot), and a stop on them failed every task that read those comments. The agent container holds no JWT credential: the GitHub OIDC request token is in the API proxy only. The masking covers the job log, not the artifacts of the run (`agent`, `usage`), which keep the agent's output as it was.

## Known gaps

The remaining sandbox gaps, the accepted risk of the push of a worker run, and the self-reported review loop are listed under [Accepted risks and open gaps]({{ '/security/' | relative_url }}#accepted-risks-and-open-gaps). The worker's `::stop-commands::` pair covers only its own pre-agent step and post-step, so it protects nothing in the agent step.
