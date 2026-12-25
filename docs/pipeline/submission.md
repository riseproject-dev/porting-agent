---
title: Submission and Handoff
parent: Pipeline
nav_order: 7
permalink: /pipeline/submission/
---

# Submission and Handoff
{: .no_toc }

After development CI passes, a human decides whether to submit upstream. Trusted automation prepares a clean branch and package, but no workflow can write to the upstream repository. The authorized human opens the upstream pull request under their own identity.

## Requesting submission

The tracking issue identifies the passing candidate head and gives the required command:

```text
/upstreaming submit-upstream revision=N head=<full head SHA>
```

The [Transition Engine]({{ '/state-machine/engine/' | relative_url }}#requesting-upstream-submission) defines command validation and the submission gate.

## Preparation

`handoff.preparing` completes four ordered steps:

1. obtain and validate a rewrite of the non-debug development series;
2. build the clean `riscv64` branch;
3. establish CI evidence for that clean head;
4. post the submission package.

The state records completed steps. A human wait can resume the incomplete step; refresh returns to planning unless an upstream PR already exists from `riscv64`.

## Rewrite and validation

An uncredentialed rewrite task reshapes the reviewed, non-debug commits to the verified contribution rules and writes the pull-request title and description. It runs its own bounded review loop against the template, contributor instructions, commit conventions, and maintainer expectations.

Trusted code verifies the series, final tree, attribution, measurable rules, template sections, commit count, and review-loop evidence. Every commit of the rewrite passes the same scope check as a push to `riscv64-dev`, and holds only content of the base or of the approved series, so a submodule commit it records is one the check after the push already read from the submodule's repository. A malformed result, an open P0, a failed check, or a rewrite that needs a code change returns work to development with feedback. Nothing is posted to `riscv64` until a rewrite is accepted.

## Clean branch and CI

The controller rebuilds the accepted series, verifies it again without a credential, and writes `riscv64` only through a narrow fork token and an exact-head lease. GitHub signs each rebuilt commit under the App identity; the controller reads the branch back before recording the clean head. It never updates this branch while an upstream PR is open from it.

When the clean tree differs from the development candidate beyond workflow-only debug changes, the controller dispatches required safe CI where possible and observes its exact head. Otherwise candidate CI can satisfy the clean-head check. Blocking failures or a moved clean branch return to development; CI that cannot be safely started or completed waits for a human. The state machine defines dispatch safety and recovery.

## Submission package and retraction

The controller posts one marked package comment after reading it back. It contains the reviewed title and description, concise instructions, a prefilled upstream PR link, and folded evidence. Rendering neutralizes untrusted mentions and links.

The human opens the upstream PR from the recorded `riscv64` head. The controller discovers and verifies it by observation, not by command: it reads every open pull request of the upstream repository and keeps those whose head is `riscv64` of the contribution fork, matched by repository id, since the `head` filter of the GitHub API names only one fork of an owner in a fork network. When no open one matches, it reads the pull requests merged since the package was posted, so a pull request merged before a controller run saw it is found too, even when its branch was deleted.

The repository and the branch identify the pull request, not its commit: one whose branch was updated from the base after the package was posted is followed at the head it has. It must also target the base branch of the contribution and be opened by a person who may post `/upstreaming` commands. A pull request closed without a merge is ignored.

To withdraw a package before the upstream PR is registered:

```text
/upstreaming retract-pr revision=N head=<clean head>
```

Retraction returns the contribution to development and leaves `riscv64` for a later submission to replace.

## Tracking another upstream pull request

A change sometimes reaches the upstream through another pull request than the one the contribution follows: a maintainer opens their own, merges a copy and closes the one from the fork, or the pull request is opened again from the same branch. Planning may also park a request because the upstream already works on the port. An authorized human then names the pull request to follow:

```text
/upstreaming track pr=NUMBER_OR_URL [reason="..."]
```

`pr` is the number of a pull request of the upstream repository, or its URL. The pull request must be open or merged. The command applies while the contribution is in upstream review, already tracks a pull request, or is parked, and it replaces the recorded upstream PR if there is one. A parked contribution leaves the park without planning again.

The pipeline can push to one branch only, `riscv64` of the contribution fork, and that decides what follows:

- A pull request opened from `riscv64` of the fork, against the base branch of the contribution, is followed like the one it replaces. The pipeline reads its CI and reviews and answers them with revisions. This needs the verified plan of the contribution: for a request parked before development, such a pull request is tracked for accounting only.
- Any other pull request is tracked for accounting only. The pipeline reads whether it is open, merged, or closed, and never pushes to it, answers its reviews, or reruns its CI. When it is merged, the contribution waits for the release like any other. When it is closed without a merge, the tracking issue asks a human to track another pull request, resume once it is open again, or park.

Tracking the pull request of the fork later returns the contribution to the usual review. The [Transition Engine]({{ '/state-machine/engine/' | relative_url }}#a-tracked-upstream-pr) defines the rows.
