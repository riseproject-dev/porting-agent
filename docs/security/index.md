---
title: Security Model
nav_order: 5
permalink: /security/
has_children: true
---

# Security Model

## Separation of authority

Trusted code authorizes and performs remote effects. Models research, plan, patch, and review without destination credentials. Effects bind the expected repository, contribution revision, Git head, and readback. Lifecycle state, issue projection, workflow artifacts, and controller effects have separate owners.

A worker's trusted push job can put unreviewed content on one fork, and during upstream review on a live upstream PR head. This accepted risk is bounded but not eliminated. See [The push of a worker run]({{ '/security/agents/' | relative_url }}#the-push-of-a-worker-run).

## Trust boundaries

| Component | Authority |
|:--|:--|
| Controller | Trusted state, tracking-issue, dispatch, and fork-effect writer. |
| Planner and Worker | Sandboxed model workflows that produce one untrusted artifact. |
| Worker review children | Read-only foreground subagents. |
| Worker push and handoff jobs | Trusted fork writers with narrowly scoped App tokens. |
| Website | Trusted deployment and preview-comment workflow. |

Pull-request validation is read-only and receives no App private key, destination token, package credential, or state-publisher environment.

## Accepted risks and gaps

Fork CI must not be able to read organization secrets or other credentials. The pipeline cannot verify that organization-level setting. The [Known Gaps]({{ '/state-machine/known-gaps/' | relative_url }}) page records remaining lifecycle deviations and accepted isolation risks.

## Pages

| Page | Contents |
|:--|:--|
| [Credentials]({{ '/security/credentials/' | relative_url }}) | Apps, tokens, and their boundaries. |
| [Agent Isolation]({{ '/security/agents/' | relative_url }}) | Agent sandbox, network, tools, and push risk. |
| [State Publication]({{ '/security/state-publication/' | relative_url }}) | How authoritative state reaches `main`. |
| [Untrusted Input]({{ '/security/untrusted-input/' | relative_url }}) | How external and model-written text remains data. |
