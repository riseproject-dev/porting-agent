---
title: Requests
parent: Pipeline
nav_order: 1
permalink: /pipeline/requests/
---

# Requests
{: .no_toc }

A request is an `upstreaming-request` issue created with the "Upstream RISC-V support" form. Intake parses and freezes it before any task reads it.

## Request form

| Heading | Required | Meaning |
|:--|:--|:--|
| Upstream repository | Yes | The GitHub project to support. |
| Packages | No | Published packages, one per line, retained as requested. |
| Upstream target branch | No | Target branch; the default branch when blank. |
| Additional notes | No | Useful technical, contribution, or operational context. |

Intake enforces the request-size and distribution-count limits in `policy.yaml`. Listed packages guide PyPI release tracking; without a package, release tracking uses the upstream GitHub release. See [Upstream review and release]({{ '/state-machine/engine/' | relative_url }}#upstream-review-and-release).

## Admission and frozen inputs

An issue becomes a queued contribution when an authorized actor created it or applied its label, it is not a duplicate, and no contribution for the project is parked. A duplicate or inadmissible request creates no contribution and is reported in the intake result.

Live contributions for the same upstream may coexist, but share a fork. The later one waits for a human rather than competing for `riscv64-dev`.

Intake stores the rendered body, digest, parsed notes, and requested branch in durable state. Later issue edits do not change existing work. Earlier immutable request forms remain supported as described by the parser; their package names are normalized as required by their form.

## Branches, refreshes, and unavailable upstreams

A refresh starts a new generation. It uses the frozen target branch unless the authorized command supplies another:

```text
/upstreaming refresh revision=N branch=NAME [reason="..."]
```

The controller follows a renamed or transferred repository. A missing or renamed target branch waits for a human; other upstream-read failures are retried under the configured budget and then wait with a classified reason. A successful later read resolves a temporary availability wait. The [Transition Engine]({{ '/state-machine/engine/' | relative_url }}#the-upstream-base-branch) defines the detailed cases.

## Status and withdrawal

The controller owns tracking-issue and project status. It maps queued work to `Todo`, planning and development to `In progress`, handoff, upstream review, and a tracked upstream PR to `In review`, and completed work to `Done`; parked or abandoned issues use `Not planned`. On the project, a parked issue is `Parked` and an abandoned one keeps its project status. A contribution that tracks an upstream PR for accounting is `In Review` there, and `Waiting for Human` once that PR is closed without a merge, like every wait for a human. Do not edit these fields manually.

To suspend a contribution without ending it, archive its item on the project; unarchive the item to resume it. [Archived issues]({{ '/state-machine/engine/' | relative_url }}#archived-issues) describes what stops.

Removing the intake label withdraws an unstarted request only. Once work exists, abandon it instead:

```text
/upstreaming abandon revision=N [reason="..."]
```

A wait for a human is also abandoned with this command. [Commands]({{ '/state-machine/engine/' | relative_url }}#commands) lists the applicable lifecycle controls.
