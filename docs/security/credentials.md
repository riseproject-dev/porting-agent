---
title: Credentials
parent: Security Model
nav_order: 1
permalink: /security/credentials/
---

# Credentials
{: .no_toc }

No workflow can write an upstream repository, and no model receives a destination credential. The controller and worker push job use narrowly scoped GitHub App tokens only in trusted code.

## Secrets and Apps

| App | Authority |
|:--|:--|
| Control, `riseproject-dev` | State publication, issue and project projection, commands, comments, and workflow dispatches in this repository. |
| Destination, `riseproject-upstreaming` | Creates and writes contribution forks, their PRs, branches, and CI. |

Private keys are selected organization secrets and identifiers are organization variables. Agents use OIDC-mediated Vertex AI access rather than a model secret, and the OIDC identity of the run for RISE RISC-V Runners rather than a stored token. Repository secrets and `GH_AW_*` secrets are forbidden; the [repository audit]({{ '/operations/setup/' | relative_url }}) checks this boundary.

## Token rules

The Controller mints one control-App token for its trusted job. Destination tokens are minted once, immediately before their single fork effect, and restricted to that fork and needed permissions. A failed App mint fails the required operation; the workflow `GITHUB_TOKEN` is never a fallback.

The worker's push job mints its fork token only after the uncredentialed preflight, on a fresh runner after the agent ends. It may mint separate least-privilege tokens for feedback replies or CI reruns. Planner and Worker agents have only read access through their GitHub MCP server.

| Holder | Purpose |
|:--|:--|
| Controller | State, issue projection, commands, dispatch, provisioning, development PR and CI, clean branch, and package. |
| Worker push job | Signed fork-series push, then optional feedback reply or CI rerun. |
| Planner notification and continuation | Plan publication and controller continuation. |
| Reproduction Image | Package publication only. |
| Website | Pages deployment or preview comment only. |

Every controller effect reads first, writes only absent state, and reads back. [Remote effects]({{ '/state-machine/engine/' | relative_url }}#remote-effects) defines their lifecycle behavior.

## Prohibitions

No workflow holds an upstream-write credential. Pull-request validation has no App key, destination token, package credential, or state-publisher environment. Website has no model or destination credential.

## What the forks' organization must not hold

A worker can push a fork workflow before trusted checks complete. `riseproject-upstreaming` must therefore have no Actions secrets, secret-valued variables, environments, or other credentials that fork CI can read. The pipeline cannot verify this organization setting; operators check it whenever settings change.

## Agents

Planner, Worker, and review children never receive destination credentials. The [Agent Isolation]({{ '/security/agents/' | relative_url }}) page describes their read access, sandbox, and the accepted fork-push risk.
