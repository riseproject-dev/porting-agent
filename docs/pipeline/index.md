---
title: Pipeline
nav_order: 3
permalink: /pipeline/
has_children: true
---

# Pipeline

A contribution moves through a fixed sequence of stages. Trusted code decides when each stage starts, authorizes every remote effect, and records the outcome in `.state/`. Models only judge: they plan, write patches, and review them. The [Security Model]({{ '/security/' | relative_url }}) explains the separation.

## Overview

```mermaid
flowchart LR
  request["Request<br/>issue with the form"] --> planning["Planning<br/>verified plan"]
  planning --> worker
  subgraph development["Development"]
    direction LR
    worker["Worker patch<br/>and its review loop"] --> ci["Development PR and CI"]
  end
  ci --> submit["/upstreaming submit-upstream"]
  submit --> handoff["Handoff<br/>riscv64 branch and package"]
  handoff --> pr["Human opens the upstream PR"]
  pr --> upstream["Upstream review and release"]
```

| Stage | What happens | Page |
|:------|:-------------|:-----|
| Request | An issue labelled `upstreaming-request` is parsed and frozen. | [Requests]({{ '/pipeline/requests/' | relative_url }}) |
| Planning | The planner researches the project and returns a plan that trusted code verifies. | [Planning]({{ '/pipeline/planning/' | relative_url }}), [Contribution Guidelines]({{ '/pipeline/contribution-guidelines/' | relative_url }}) |
| Development | The worker proposes a bounded patch on a fork, reproduced in the `riscv64` image, and reviews it with fresh reviewers before trusted code publishes it. | [Development]({{ '/pipeline/development/' | relative_url }}) |
| Reports and History | Each task reports what it tried, and a later task reads that history. | [Reports and History]({{ '/pipeline/history/' | relative_url }}) |
| Submission | A human requests submission; trusted workflows prepare the upstream branch and a package. | [Submission and Handoff]({{ '/pipeline/submission/' | relative_url }}) |
| Upstream review and release | The controller observes the upstream PR and its review. Once merged, it waits for the release: PyPI coverage of a recorded contract, else the first PyPI release of the project's distributions, or, for a project with none, the first GitHub release of the upstream repository, that contains the merge and has a linux riscv64 wheel or asset. | [Transition Engine]({{ '/state-machine/engine/' | relative_url }}#upstream-review-and-release) |

## Branches

A fork is shared by every contribution whose upstream is in its fork network, since GitHub allows one fork per network in an organization. Each contribution has two branches of its own on it, which fork provisioning allocates and the record keeps; every reader takes them from the record, and each has its own writers.

| Branch | Record field | Purpose | Written by |
|:-------|:-------------|:--------|:-----------|
| Upstream branch | `fork.upstream_ref` | The head of the upstream pull request. | The handoff workflow, and in upstream review the worker's publication of a revision task |
| Development branch | `fork.head_ref` | Development: the upstream branch's name with `-dev`. Fork provisioning creates it from the frozen base. A worker task, the development PR, its CI, and head observation use it. Nothing changes it for upstreaming. | Fork provisioning and the worker's publication |
| Base branch | `fork.base_ref` | The base of the development PR: the upstream branch's name with `-base`, at the frozen base, so the PR shows exactly the contribution's commits. It never moves. | Fork provisioning only, once |

The upstream branch is named `riscv64-<upstream owner>`, with `-<target branch>` when the request names an upstream target branch: `riscv64-example-org` and `riscv64-example-org-dev` for `example-org/widget`, and `riscv64-example-org-feature-awesome` for its target branch `feature-awesome`. The repository name is not in it, since the fork carries it. Each part is lowercased and reduced to letters, digits and dashes, so a name has no `/` and never shares a ref prefix with another branch, and a name is at most 120 characters. The base branch of `example-org/widget` is `riscv64-example-org-base`. When another contribution of the same fork already holds the name (or the development or base name beside it), or the name would end in `-base`, the tracking issue number is appended: `riscv64-example-org-6`. Contributions provisioned before per-contribution branches keep `riscv64-dev` and `riscv64`, and their development PR keeps its base, the fork's branch named like the upstream base; the record migration wrote these into their records, and nothing renames a branch.

## Following a contribution

- The [status page]({{ '/status/' | relative_url }}) shows every contribution, its state, and its event log.
- The [state machine]({{ '/state-machine/' | relative_url }}) defines every state and transition.
- Humans steer a contribution with `/upstreaming` commands on its tracking issue. The [commands]({{ '/state-machine/engine/' | relative_url }}#commands) section lists them, and the tracking issue offers the next commands that apply.
- A human wait is not forgotten: the controller posts [reminders]({{ '/state-machine/engine/' | relative_url }}#reminders) at a fixed cadence.
