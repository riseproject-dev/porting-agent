---
title: Planning
parent: Pipeline
nav_order: 2
permalink: /pipeline/planning/
---

# Planning
{: .no_toc }

Planning turns a frozen request into a verified plan. The planner researches and proposes; trusted code validates, records, and publishes the result.

## Research and project record

The planner examines upstream history and contribution policy, build, test and release topology, dependencies, prior architecture work, CI, maintainers, tracking-issue discussion, and the project's contribution guidelines. It records the project's languages, build systems, build and test methods, release channels, and linux/riscv64 toolchain state.

The dependency audit covers the project's build and test dependencies and downloaded CI tools in their ecosystem, including relevant native libraries, targets, images, and language-specific tooling. Python projects are checked against PyPI and the RISE index. Lack of a Python package or release is not itself a reason to park.

The planner reads the `port-project` skill (`skills/port-project/`) before it researches, and follows it: how to research a project, how to add riscv64 to its build, CI and release, by topic and by language, with the review feedback it comes from. The skill holds the porting knowledge that applies to any port; the planner prompt holds only what belongs to this pipeline: the plan fields, the decisions and the gates.

## Immutable tasks and prior work

For a due contribution, the controller commits an immutable task file and history before dispatching exactly one planner run. Trusted workflow steps resolve the task from its inputs; the model neither selects nor launches work. Failed launches and incomplete results are recovered under [Recovery and Retries]({{ '/operations/recovery/' | relative_url }}).

Every planner receives the complete contribution history: earlier plans and attempts, relevant patches and CI logs, and tracking discussion. It must account for failed, rejected, or abandoned approaches before proposing one again. Authority-owned conversation is the owner's direction; other conversation is untrusted research. See [Reports and History]({{ '/pipeline/history/' | relative_url }}).

## Plan decision

| Decision | Meaning |
|:--|:--|
| `develop` | Propose a bounded patch with allowed paths and an admission class. |
| `park` | Stop pending a human refresh or override. |
| `close` | End work because requested packages already have confirmed PyPI riscv64 support. |

A close is confirmed independently from PyPI, including matching upstream metadata. Existing support in another ecosystem leads to a park, not a close. The [Transition Engine]({{ '/state-machine/engine/' | relative_url }}#the-plan-decides) defines the resulting state transitions.

## Validation and publication

The planner uploads one bounded `porting-out` artifact, or explicitly reports incomplete research. Trusted steps validate the task binding, plan schema, research coverage, scope, and [contribution guidelines]({{ '/pipeline/contribution-guidelines/' | relative_url }}). A separate record job verifies the artifact and digest again before publishing.

New plans use schema version 4, which adds series requirements. Older plans remain readable. The schema and `plan_gate` are the authoritative field and validation definitions.

The tracking issue has one App-authored plan comment, updated in place after a re-plan. It presents short highlights, decision, scope, next steps, selected CI and ecosystem evidence, and folded detail. References are quiet, explicit links. If the comment would exceed GitHub's limit, whole folded sections are replaced by a reference to their immutable plan evidence, never cut mid-text. The publication marker and revision prevent duplicate or stale updates.

A failed or interrupted planner run fails closed and is recovered by the controller.
