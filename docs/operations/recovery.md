---
title: Recovery and Retries
parent: Operations
nav_order: 4
permalink: /operations/recovery/
---

# Recovery and Retries
{: .no_toc }

The pipeline continues after failures without duplicating effects or inventing Results. Trusted workflows continue the controller; workflow-completion events and scheduled ticks are fallbacks.

## Core recovery rules

Invalid task files, malformed artifacts, incomplete research, unavailable Results, and exhausted budgets fail closed. A task is dispatched only after its immutable task file and history are committed. A task whose launch never appears, or whose run ends without a usable Result, receives a fresh task under the normal budgets; its original task is never launched again.

A planner record job interrupted after validating a Result can be recovered from its bounded publication artifact. The controller revalidates its identity and inputs, reconstructs only missing deterministic output, and retries an idempotent plan comment. It neither reruns the planner nor fabricates a Result.

Runs waiting for a hosted runner are not charged. A failure before an agent starts, or a model-provider failure that produces no Result, is a pipeline failure: the task is held and relaunched free on the configured backoff or after relevant code changes. A task failure after contribution work began uses the ordinary task budget.

## The four retry counters

Each counter is configured in `policy.yaml`. Exhaustion creates a human wait whose pending action names the counter; `/upstreaming resume` restarts only that counter.

| Counter | Counts | Default limit | Resets |
|:--|:--|:--|:--|
| `task_total` | All allocated tasks in a generation. | 36 | New generation or matching resume. |
| `failed_tasks` | Consecutive unsuccessful agent tasks. Pipeline failures, human questions, and branch movement do not count. | 3 | Passing CI, accepted plan or rewrite, actionable review, refresh, or matching resume. |
| `test_reruns` | CI reruns for one exact head. | 2 | Head change or matching resume. |
| `github_failures` | Failed controller effects and transient upstream reads. | 3 | Successful confirmation or matching resume. |

Transient upstream reads count at most once per configured time slot and require both the count and elapsed outage time before exhaustion. The [Transition Engine]({{ '/state-machine/engine/' | relative_url }}#task-identity-and-budgets) defines every row and pending action.

## Human recovery

When repairs are exhausted, a human can add direction and `/upstreaming resume`, request complete replanning with `/upstreaming refresh`, or `/upstreaming park`. Resume never replans by itself.

When the upstream PR was closed without a merge because the change went upstream through another pull request, `/upstreaming track pr=NUMBER_OR_URL` has the contribution follow that one instead. It applies during upstream review and after a park, also for a request planning parked because the upstream already works on the port. See [Tracking another upstream pull request]({{ '/pipeline/submission/' | relative_url }}#tracking-another-upstream-pull-request).

Controller effects read first, write only absent state, and read back. A failed or ambiguous call takes no lifecycle row; a later tick starts from another read, preventing duplicate PRs, branches, and package comments. Repeated effect failures wait for a human. Inspect the Controller summary, correct the cause, then resume.

Provisioning failures follow the same pattern. Temporary failures retry; a definite fork conflict, invalid fork, or refused configuration waits immediately. Correct the fork or App installation, then resume. A failed App-token mint never falls back to `GITHUB_TOKEN`: provisioning mint failures fail the controller run, while other effect mints fail only their effect.

A fork-network conflict is never resolved automatically. Decide which contribution keeps the fork, park or finish the other contribution, make any required organization-level correction, then resume the waiting request.

## Handoff and deleted issues

During `handoff.preparing`, the controller preserves completed rewrite, clean-head, and CI steps. A resume retries only the first incomplete step. Refresh returns to planning when the approved series cannot proceed; it is refused while an upstream PR from `riscv64` is open.

A confirmed deleted tracking issue withdraws its contribution without posting further output. Its fork and pull requests remain for an operator to remove if wanted. Human-facing ledger output is idempotent and is repaired by later ticks.

## Repairing tracking-issue output

Human-facing ledger entries, failure replies, and terminal reactions scan durable state and hidden markers. A failure after the state commit is repaired by a later tick without duplicate comments.

See [State Publication]({{ '/security/state-publication/' | relative_url }}) for state retries and [Remote effects]({{ '/state-machine/engine/' | relative_url }}#remote-effects) for controller effects.
