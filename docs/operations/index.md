---
title: Operations
nav_order: 4
permalink: /operations/
has_children: true
---

# Operations

This section is for the people who run the porting agent.

## What to watch

- The [status page]({{ '/status/' | relative_url }}) shows every contribution and its event log.
- The controller's `tick` job writes its report, with the alerts, to its step summary under "Porting reconciliation" and uploads it as part of the `porting-control-receipts` artifact. Alerts call out work that needs a person, such as a development PR, an upstream branch or a submission package that the controller could not write and read back, a task held for a failure of the pipeline, or a processing error in one contribution. It is the controller's only reporting job: there is no separate read-only report.
- The log of a tick, on the `Tick` step and in `controller.log` of the same artifact, names every step of the tick at INFO when it starts and when it ends, with its duration and the reads it sent and the HTTP cache revalidated (`collect.step`): the reads of the inputs, the reconciliation and, inside it, each tracking issue (`tracking issue #N`), which runs every step of the tick for that issue and counts the reads of its own thread; four issues run at once, so the lines of their steps interleave. Each write is logged as it is sent. Each answer to a read is logged at DEBUG with its HTTP status and the validator the request carried (`collect._log_answer`), so a `304` is a read the HTTP cache revalidated and a `200` after `If-None-Match` is one whose stored entry no longer matched; the controller workflow runs the tick with `--verbose`, so these lines are in the log of every tick. Once 30 seconds passed without a progress line the next read is logged at INFO with the reads so far (`collect.HEARTBEAT_SECONDS`), so a long run of reads always shows. A contribution whose processing fails is logged as a warning before the tick is computed again without it.
- Contributions that wait for a human carry a pending action on their tracking issue, and the controller posts [reminders]({{ '/state-machine/engine/' | relative_url }}#reminders).
- `scripts/cost-analysis.py` reports the model cost of the Worker and Planner runs, per workflow, per task kind, per tracking issue and, with `--runs`, per run. It reads the token usage each run records in its `usage` artifact (or the Pi stream log of its `agent` artifact), counting the main agent and every subagent, and prices it at the per-million-token rates its options give. On a terminal its tables are padded into aligned columns. With `-v` it also prints, on stderr, one line per workflow run it reads, with its cost or why it is skipped. See `python3 scripts/cost-analysis.py --help`.

## Pages

| Page | Contents |
|:-----|:---------|
| [Repository Setup]({{ '/operations/setup/' | relative_url }}) | Reviewed repository settings, bootstrap resources, and the canonical request. |
| [Workflows]({{ '/operations/workflows/' | relative_url }}) | Every workflow, who owns it, and what renaming one involves. |
| [Reproduction Image]({{ '/operations/reproduction-image/' | relative_url }}) | The `riscv64` image the worker reproduces builds in. |
| [Recovery and Retries]({{ '/operations/recovery/' | relative_url }}) | How the pipeline continues and recovers after a failure. |
| [Website]({{ '/operations/website/' | relative_url }}) | How these pages and the status page are built, previewed, and deployed. |

## Repository layout

Root Python modules own trusted control behavior. There is no package wrapper and no `src/` tree.

- Schemas are under `schemas/`, operational utilities under `scripts/`, and tests under `tests/`.
- Commands live in their owning modules. There is no aggregate entry point.
- `policy.yaml` is the reviewed policy. Its `read_only` flag stops the controller from publishing state, making any remote effect, or launching any workflow, and the push job of a worker run that is already running from pushing to its fork.

For the commands that validate a change locally, see the [README](https://github.com/riseproject-dev/porting-agent#local-validation).
