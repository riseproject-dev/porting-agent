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
  request["Request<br/>issue with the form"] --> fork["Fork<br/>and development branch"]
  fork --> planning["Planning<br/>verified plan"]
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
| Request | An issue labelled `upstreaming-request` is parsed and frozen, and the controller creates the contribution's fork and development branch. | [Requests]({{ '/pipeline/requests/' | relative_url }}) |
| Planning | The planner researches the project and returns a plan that trusted code verifies. | [Planning]({{ '/pipeline/planning/' | relative_url }}), [Contribution Guidelines]({{ '/pipeline/contribution-guidelines/' | relative_url }}) |
| Development | The worker proposes a bounded patch on a fork, reproduced in the `riscv64` image, and reviews it with fresh reviewers; its run pushes the commits to the fork, and trusted checks on the pushed commits decide whether the controller accepts them. | [Development]({{ '/pipeline/development/' | relative_url }}) |
| Reports and History | Each task reports what it tried, and a later task reads that history. | [Reports and History]({{ '/pipeline/history/' | relative_url }}) |
| Submission | A human requests submission; a rewrite task and the controller prepare the upstream branch and a package. | [Submission and Handoff]({{ '/pipeline/submission/' | relative_url }}) |
| Upstream review and release | The controller observes the upstream PR and its review. Once merged, it waits for the release: PyPI coverage of a recorded contract, else the first PyPI release of the project's distributions, or, for a project with none, the first GitHub release of the upstream repository, that contains the merge and has a linux riscv64 wheel or asset. | [Transition Engine]({{ '/state-machine/engine/' | relative_url }}#upstream-review-and-release) |

## Branches

Each contribution has a fork of its own in `riseproject-upstreaming`, one per upstream repository, with the same two branches, and each has its own writers. The names are defined in one place (`pipeline/branches.py`), and no automated writer writes any other branch of the fork.

| Branch | Purpose | Written by |
|:-------|:--------|:-----------|
| `riscv64-dev` | Development. The controller creates it at the bound base commit before planning. A worker task, the development PR, its CI, and head observation use it. Nothing changes it for upstreaming. | The provisioning pass of the controller and the push job of a worker run |
| `riscv64` | The head of the upstream pull request. | The controller, when it builds the upstream branch for a submission, and in upstream review the push job of a revision task's worker run |

The development PR is `riscv64-dev` into the fork's branch named like the upstream base (`upstream.base_ref`, for example `main` or `master`), so the project's `pull_request` branch filters match it. The pipeline never writes that branch.

## Following a contribution

- The [status page]({{ '/status/' | relative_url }}) shows every contribution, its state, and its event log.
- The [state machine]({{ '/state-machine/' | relative_url }}) defines every state and transition.
- Humans steer a contribution with `/upstreaming` commands on its tracking issue. The [commands]({{ '/state-machine/engine/' | relative_url }}#commands) section lists them, and the tracking issue offers the next commands that apply.
- A human wait is not forgotten: the controller posts [reminders]({{ '/state-machine/engine/' | relative_url }}#reminders) at a fixed cadence.
- Every issue and pull request the pipeline names in what it posts (tracking issue entries, the plan comment, command replies, the submission package, the development PR body and its comments, review replies, the review loop comment) is a full link whose text is `owner/repo#N`, such as ``[`riseproject-upstreaming/tiktoken#1`](https://github.com/riseproject-upstreaming/tiktoken/pull/1)`` (`comment_links.link_references`, `comment_links.issue_link`). A bare `#N` would name an issue of the repository the comment is posted in, which is often not the one meant: the tracking issue is in this repository, the development PR in the fork, and the issues the worker cites are upstream. A `#N` of text the pipeline posts is read in the repository it was written for (the upstream for the plan, the worker and the status entries, this repository for a command a human posted), and one of no known repository is put in a code span, linked to nothing.
