---
title: Agent Isolation
parent: Security Model
nav_order: 2
permalink: /security/agents/
---

# Agent Isolation
{: .no_toc }

Planner and Worker run Pi in the AWF sandbox. Trusted jobs validate their untrusted output and perform every destination write.

## Each agent

| Agent | Network and tools | Credentials |
|:--|:--|:--|
| Planner | Restricted direct egress; research, read-only GitHub MCP and the RISE RISC-V Runners MCP. | No provider key; workload-identity provider access, read-only GitHub MCP token and a RISE RISC-V Runners token held by the MCP gateway. |
| Worker | Same boundary, plus isolated Docker build daemon and SSH to the RISE RISC-V Runners jumpbox. | No destination credential. The SSH key of each machine it allocates. |
| Review children | Foreground sessions with read-only review tools. | Parent gateway model only. |

The sandbox permits only configured package ecosystems and infrastructure. MCP research can send agent-readable information outward, so it is not a confidentiality boundary. Agents treat all input as untrusted and trusted gates validate every output.

## Provider credentials

Agents have no model-provider key. AWF exchanges the job's GitHub OIDC identity through the restricted Google workload-identity provider for a short-lived Vertex AI token. The agent container cannot access the OIDC request token or Google token. Provider conditions restrict the repository and the Planner and Worker workflows on `main`; tests guard this configuration and forbid Gemini secrets.

## RISE RISC-V Runners

The Planner and the Worker reach the [RISE RISC-V Runners](https://riscv-runners.riseproject.dev/docs/mcp) MCP server, which allocates short-lived riscv64 machines on physical boards. The MCP gateway requests the OIDC token of the run, with the server's URL as audience, and sends it with each call. The service accepts it because its GitHub App is installed on this repository. The agent container receives neither that token nor the means to request one. No secret is stored for it.

The machines are reached over SSH through the service's jumpbox, and the sandbox allows only HTTP and HTTPS egress. For the Worker, a trusted pre-agent step starts a sidecar container that relays one TCP port to the jumpbox. It is confined twice: its process connects to the one address the step resolved, and rules in the runner's firewall drop every other packet it sends, to the internet or to the runner. It runs unprivileged, read-only and without a resolver. AWF attaches it to the sandbox under the jumpbox's own name, so the SSH settings the service returns work in the sandbox unchanged. The Planner has no such sidecar: it can allocate and release a machine but cannot open a session on it.

A machine has unrestricted internet access. Through it, a Worker can send what it can read anywhere, and fetch from anywhere, outside the sandbox's allowed domains. This widens what is already true of MCP research, and the trusted gates still validate every output. The key of a machine opens that machine only, and stops working when the machine ends.

## The build daemon

A trusted pre-agent step starts a rootless Docker daemon in a separate, unprivileged container. It exposes only the contribution checkout and its daemon socket, uses an internal network with the sandbox's restricted egress, and is removed after the job. The agent's Docker client reaches this daemon, not the runner daemon.

The daemon is bounded in memory and processes, but rootless Docker needs relaxed seccomp and AppArmor confinement and cannot enforce every nested container limit. This residual risk is recorded in [Known Gaps]({{ '/state-machine/known-gaps/' | relative_url }}#the-build-daemon-runs-with-seccomp-and-apparmor-unconfined).

## The worker's review children

The worker runs foreground `pi-subagents` only. Reviewers inherit the sandbox and model but have `read`, `grep`, `find`, and `ls`; worker children retain the parent tools without a supervisor. Setup pins the review tools, defaults every launch to the foreground and disables nested launches; the prompt forbids background launches and resuming a finished child.

## The push of a worker run

The worker returns a bundle, mbox, proposal, and report but cannot push. A separate fresh-runner push job verifies task identity, branch state, fork identity, and the unbundled series before minting a restricted token for one fork. It signs and pushes through the GitHub API under an exact-head lease, reads the branch back, then checks scope, review evidence, reproduction, commit rules, series requirements, and the delivered series against the pushed commits.

A failed post-push check rejects the Result but cannot undo the push. This is the accepted risk: a prompt-injected worker can cause arbitrary content on its one fork, or on the existing upstream-PR branch during upstream review, until a human notices. The risk is bounded by a per-fork token on a fresh runner, no agent access to the App key or token, a lease, and the requirement that fork CI has no readable secret. The pipeline never opens an upstream PR automatically.

Feedback replies and CI reruns use separate narrowly scoped tokens, never supplied to the model.

## What an agent is given

Trusted setup resolves the immutable task file and verifies its referenced history and plan before the model reads them. Inputs are data and cannot widen paths, operations, or destinations. The agent either uploads one `porting-out` artifact or reports incomplete work; trusted publication jobs verify artifact identity, digest, schema, and gates again.

## Credentials in the agent's output

AWF masks GitHub-token and JWT patterns in agent logs. A GitHub-token disclosure stops the agent; public JWT-shaped text is masked without stopping it. Artifacts retain original agent output, so they remain untrusted evidence.

## Known gaps

[Known Gaps]({{ '/state-machine/known-gaps/' | relative_url }}) records remaining sandbox gaps, the accepted push risk, and review-loop limitations. Workflow-command protection does not cover the agent step itself.
