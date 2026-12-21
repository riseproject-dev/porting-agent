---
title: Requests
parent: Pipeline
nav_order: 1
permalink: /pipeline/requests/
---

# Requests
{: .no_toc }

A request is an issue in the control repository, created from the "Upstream RISC-V support" form and labelled `upstreaming-request`. Intake parses it and freezes it before any later task reads it.

<details open markdown="block">
  <summary>Contents</summary>
  {: .text-delta }
1. TOC
{:toc}
</details>

## The request form

The form is language agnostic. Intake parses four stable headings:

| Heading | Required | Meaning |
|:--------|:---------|:--------|
| Upstream repository | Yes | The project's GitHub repository, for example `https://github.com/owner/project`. |
| Packages | No | The packages the project publishes, one per line, in any ecosystem (PyPI, crates.io, npm, Go modules, Maven, and so on). Kept as written and recorded in the contribution's `distributions` field. |
| Upstream target branch | No | The branch the work targets. Leave it blank to use the default branch. |
| Additional notes | No | Language, toolchain, build system, recipes, patches, dependencies, runner constraints, contribution rules, or contact. |

Package names are read from PyPI in two places. A plan's decision to close the request is confirmed only by a PyPI project that names the upstream repository; see [Planning]({{ '/pipeline/planning/' | relative_url }}#the-plans-decision). After the upstream pull request is merged, release tracking reads each listed package on PyPI and waits for the first official release after the merge whose tag contains the merge commit and that has a linux `riscv64` wheel. A listed package that PyPI does not have is referred to an operator. A request that lists no package waits instead for the first GitHub release of the upstream repository that contains the merge and has a linux `riscv64` asset.

Two limits in `policy.yaml` apply:

- A request body larger than `intake.max_request_bytes` (16384) is refused.
- A request that lists more than `intake.max_distributions` (32) packages is refused.

## Admission

Intake creates a `queued` contribution from a parsed request only when all of these hold:

- Its author is an authorized command actor (`command_authority.actor_ids` in `policy.yaml`), or an authorized actor added the `upstreaming-request` label to it. Until then the request waits for acceptance (`await_acceptance`). Anyone else adding the label accepts nothing.
- The project is not parked: no contribution for the same upstream repository is in `parked`. A new request cannot resume a parked project (decision `parked`). A parked project is restarted with `/upstreaming refresh` on its own tracking issue.
- The issue was not processed already. Otherwise the request is a duplicate (decision `duplicate`).

A request for an upstream repository that another live contribution works on, under its current name or an earlier one that GitHub redirects, is admitted as a contribution of its own. Both develop on the one fork of that upstream in `riseproject-upstreaming`, so the fork provisioning of the later one waits for a human (`branch_conflict`) while the earlier one, neither parked nor closed, develops on the fork's `riscv64-dev`: park or close one of them, then resume the other.

A request that is not admitted gets no contribution. Its decision and detail are recorded in the tick report's `intake` list.

## What intake freezes

Intake freezes the exact rendered body, its SHA-256, the parsed notes, and the optional target branch into durable contribution state. No later edit of the issue can affect a task that has already been planned from it. A later task reads the frozen body, never the live issue.

## Earlier request forms

Compatibility is limited to earlier forms that were each an immutable contract:

- A form whose package field was named for PyPI distributions.
- The package request form that preceded it.
- A freeform issue titled `<name> riscv64 support` whose body links exactly one GitHub repository.

All of them name PyPI distributions. At least one is required, and each is normalized as PEP 503 says.

The headings of different forms are never mixed in one request.

## Target branch and refresh

A refresh from `parked` starts a new generation on the same target branch, read again from the frozen body. A request that named no branch is bound to the upstream default branch of the time the refresh starts. To name another branch for the new generation, post:

```text
/upstreaming refresh revision=N branch=NAME [reason="..."]
```

## When the upstream cannot be read

The controller reads the upstream repository and base branch on every tick while it needs them. A renamed or transferred repository is followed: the record takes the name GitHub gives it now (`upstream.full_name`), while the contribution id, its project, its tracking issue and its fork keep their names. A failed read is classified, and the contribution waits for a human only when waiting is the right answer.

| Cause | What the contribution does |
|:------|:---------------------------|
| The target branch does not exist or was renamed | Waits at once with `base_branch_unavailable`. It does not retry. |
| GitHub names the repository otherwise (renamed or transferred, same repository id) | No failure: the repository is read under its new name, and the contribution follows it. |
| Any other failed read: network or server errors, rate limits, a repository that cannot be read | Retried, counted at most once per slot. |

Failed reads are counted at most once per slot:

- A slot is `retries.source_unavailable_minutes` divided by `retries.github_failures`, measured from the first counted failure. With the current 60 minutes and limit of 3, a slot is 20 minutes.
- Ticks that come early, late, or in bursts count once per slot.
- The retries continue until both thresholds are met: at least 60 minutes since the first counted failure, and 3 counted failures (`github_failures`).
- The read that meets both is counted at once.

Then the contribution waits with `base_branch_unavailable`, or with `upstream_unavailable` when most of the counted reads could not read the repository itself.

How each wait ends:

- A wait that failed reads caused ends on its own once the upstream can be read again.
- A missing or renamed base branch needs a human: resume once it can be read again, or park the contribution and then post `/upstreaming refresh revision=N branch=NAME [reason="..."]` with the new branch.

A base branch renamed while the upstream PR is open is followed without a human once the verified PR targets the new name. A rename before the PR is opened is followed once the PR targets the name GitHub redirects the base to. The [Transition Engine]({{ '/state-machine/engine/' | relative_url }}#the-upstream-base-branch) describes the rows in full.

## Status and labels of the tracking issue

The tracking issue shows the phase of the contribution, and the "Porting Agent" organization project shows the same status: `Todo` while it is queued, including while its fork is provisioned, `In progress` while it plans or develops, `In review` from the handoff through the upstream review, `Done` once the upstream PR is merged, while the release is awaited and once it is released, and, on the issue only, `Not planned` when it is parked or abandoned (the project keeps its status then). A wait for a human and a pause keep the status of the phase. A parked contribution also carries the label `upstreaming-parked`, an abandoned one `upstreaming-abandoned`; both are removed when it restarts. `Done` and `Not planned` close the issue; commands such as `/upstreaming refresh`, `resume`, and `submit-upstream` work on a closed tracking issue, and restarting a parked or abandoned contribution reopens it. Do not move the status by hand: the controller sets it back on its next run. The full mapping is in the [Transition Engine]({{ '/state-machine/engine/' | relative_url }}#tracking-issue-status-and-labels).

## Withdrawing a request

Removing the intake label withdraws a request only before it has requested any task: in `queued.idle`, in `queued.provisioning`, or in `planning.idle` before its planning task is allocated (no task, no plan and no refresh recorded). A fork the controller already created for it is left as it is. Once a task exists, or once a request waits for a human, for example in `queued.waiting_human` because its target branch is unavailable or its fork could not be provisioned, it is withdrawn by abandoning it:

```text
/upstreaming abandon revision=N [reason="..."]
```
