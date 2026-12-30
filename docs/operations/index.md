---
title: Operations
nav_order: 4
permalink: /operations/
has_children: true
---

# Operations

This section is for people who operate the porting agent.

## What to watch

- The [status page]({{ '/status/' | relative_url }}) shows each contribution, state, and event log.
- The Controller `tick` summary and `porting-control-receipts` artifact report alerts, effects, and reconciliation details. Alerts identify work that needs a person or a pipeline repair.
- Controller logs show tick steps, durations, writes, and cached GitHub reads. The output of a tracking issue is written in one block when the issue ends, so issues ticked at the same time do not mix; each line keeps the time it was logged. A failure in one contribution is logged and isolated from the next reconciliation pass.
- Human waits name their pending action on the tracking issue and receive [reminders]({{ '/state-machine/engine/' | relative_url }}#reminders).
- `python3 scripts/cost-analysis.py` reports Planner and Worker model cost by workflow, task kind, issue, or run. Use `--help` for filters and pricing options.

## Pages

| Page | Contents |
|:--|:--|
| [Repository Setup]({{ '/operations/setup/' | relative_url }}) | Reviewed settings and bootstrap resources. |
| [Workflows]({{ '/operations/workflows/' | relative_url }}) | Workflow ownership, triggers, and task dispatch. |
| [Reproduction Image]({{ '/operations/reproduction-image/' | relative_url }}) | The worker's riscv64 build image. |
| [Recovery and Retries]({{ '/operations/recovery/' | relative_url }}) | Recovery behavior and retry budgets. |
| [Website]({{ '/operations/website/' | relative_url }}) | Site generation, previews, and deployment. |

## Repository layout

Root Python modules own trusted control behavior. Schemas are in `schemas/`, utilities in `scripts/`, tests in `tests/`, and `policy.yaml` is the reviewed policy. Its `read_only` setting prevents state publication, remote effects, task launches, and worker pushes. The [README](https://github.com/riseproject-dev/porting-agent#local-validation) lists local validation commands.
