---
title: Pipeline
nav_order: 3
permalink: /pipeline/
has_children: true
---

# Pipeline

A contribution follows a fixed lifecycle. Trusted code starts stages, authorizes remote effects, and records outcomes in `.state/`; models plan, patch, and review. The [Security Model]({{ '/security/' | relative_url }}) explains the boundary.

## Overview

```mermaid
flowchart LR
  request[Request] --> fork[Fork and development branch]
  fork --> planning[Verified plan]
  planning --> development[Development and CI]
  development --> submit[Human requests submission]
  submit --> handoff[Clean branch and package]
  handoff --> pr[Human opens upstream PR]
  pr --> upstream[Upstream review and release]
```

| Stage | Outcome | Page |
|:--|:--|:--|
| Request | Intake freezes an authorized issue and provisions an isolated fork. | [Requests]({{ '/pipeline/requests/' | relative_url }}) |
| Planning | A planner researches the project; trusted code validates its plan. | [Planning]({{ '/pipeline/planning/' | relative_url }}) |
| Development | A worker proposes a bounded patch, reproduces it on riscv64, and submits it to fork CI. | [Development]({{ '/pipeline/development/' | relative_url }}) |
| History | Later tasks receive prior plans, attempts, feedback, and relevant CI output. | [Reports and History]({{ '/pipeline/history/' | relative_url }}) |
| Submission | A human authorizes a clean upstream-ready series and package. | [Submission and Handoff]({{ '/pipeline/submission/' | relative_url }}) |
| Upstream | The controller observes review, merge, and release evidence, also for a pull request a human has it track. | [Transition Engine]({{ '/state-machine/engine/' | relative_url }}#upstream-review-and-release) |

## Branches

Each contribution uses its upstream's fork in `riseproject-upstreaming`. Automated writers use only these branches:

| Branch | Purpose | Writer |
|:--|:--|:--|
| `riscv64-dev` | Development and fork CI. | Provisioning and worker push jobs. |
| `riscv64` | Clean head for the human's upstream PR. | The controller and upstream-revision workers. |

The development PR targets the fork branch corresponding to the upstream base branch. The pipeline never writes that base branch. Branch names and writers are defined in `pipeline/branches.py`.

## Following a contribution

- The [status page]({{ '/status/' | relative_url }}) shows its state and event log; the [state machine]({{ '/state-machine/' | relative_url }}) is authoritative for transitions.
- Authorized humans steer work with `/upstreaming` commands on the tracking issue. Applicable commands and reminders are posted there.
- Pipeline-posted issue and pull-request references are full, unambiguous links. See `comment_links` for the rendering rules.
