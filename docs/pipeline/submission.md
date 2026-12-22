---
title: Submission and Handoff
parent: Pipeline
nav_order: 7
permalink: /pipeline/submission/
---

# Submission and Handoff
{: .no_toc }

When CI passes on the development head, a human decides whether to submit upstream. A rewrite task and the controller then prepare a clean branch and a submission package; the human opens the upstream pull request under their own identity. No workflow holds a credential that can write an upstream repository. See [Credentials]({{ '/security/credentials/' | relative_url }}).

<details open markdown="block">
  <summary>Contents</summary>
  {: .text-delta }
1. TOC
{:toc}
</details>

## Requesting submission

At the submission gate the tracking issue names the candidate head on which CI passed and shows the command to post:

```text
/upstreaming submit-upstream revision=N head=<full head SHA>
```

See [Requesting upstream submission]({{ '/state-machine/engine/' | relative_url }}#requesting-upstream-submission) for the exact rules.

## One state, four steps

After the command, everything automatic happens in one state, `handoff.preparing`. The record holds which step is done, and each pass of the controller does the first step that is not done:

1. the rewrite task, until a rewrite is accepted;
2. the upstream branch `riscv64`, until its clean head is recorded;
3. the tests on the clean head, until they passed;
4. the submission package, after which the contribution waits for the upstream pull request.

The status page shows the step in progress. A step that needs a person leads to one human wait, whose pending action names the cause; `/upstreaming resume` returns to `handoff.preparing`, and the step that is not done is done again. `/upstreaming refresh` leaves the wait for complete planning instead, unless a pull request is open from `riscv64`. See [The submission rewrite]({{ '/state-machine/engine/' | relative_url }}#the-submission-rewrite).

## The rewrite

An uncredentialed rewrite task reshapes the non-debug commits of the approved `riscv64-dev` series after the plan's commit conventions. It also writes the pull request title and description after the project's template and contributing instructions.

## Trusted checks without a token

Trusted code checks the rewrite without a token:

- every commit of the series, and that the final tree is the same; each commit is validated against the base like a development push, workflow content included, so a workflow file references only secret names it references at the base (see [The push]({{ '/pipeline/development/' | relative_url }}#the-push));
- the attribution trailers;
- the measurable commit rules;
- the template sections;
- the number of commits;
- the review loop of the worker's report, with no P0 finding open.

## The review of the rewrite

Before it returns, the rewrite task reviews its own series and text with the review loop (fresh reviewers, at most 3 rounds), against:

- the pull request template;
- the contributing instructions;
- the commit conventions;
- the reviewers' expectations.

A rewrite that fails a trusted check, leaves a P0 finding of its review open, or reports that the series cannot be shaped without a code change returns the contribution to development. The reasons are recorded and become the feedback of the next development task. Nothing is posted and `riscv64` is not written. A Result that is not usable (malformed, for another task or series, without its series, or with a review loop that is missing or contradicts itself) is not a verdict. The task is retried within `failed_tasks` and `task_total` instead.

## Building `riscv64`

The controller builds `riscv64` itself, in its own run. It rebuilds the reviewed series from the artifact of the rewrite and checks it again with no credential in the process. Then it reads `riscv64`: a branch that already holds the rebuilt series signed is recorded and nothing is written. Otherwise the controller mints a token of the forks' organization App for the one fork, creates each reviewed commit again through the Git Data API of the fork with its tree and message and no author or committer, so that GitHub signs it under the App's identity, creates or replaces `riscv64` at the signed head under an exact-head lease on the head it read, and reads the branch back. Each signed commit is rebuilt locally from the payload and signature GitHub returns and must hash to the SHA GitHub gave it. The clean head is recorded (`confirm_clean_head`) only on that read-back, and it is the signed head: the rebuilt head is deterministic and identifies the reviewed series, while the signed head has the same trees and messages and its own SHA, since GitHub dates it. A series that cannot be signed writes nothing and counts as a failed call. The upstream PR must point at the recorded clean head, so its commits are signed and a project that requires signed commits accepts it as the package opens it. A failed call records nothing and the next controller run reads again; after `retries.github_failures` (3) passes in a row with a failed call (`github_failures`) the contribution waits for a human. The branch is never written while a pull request is open from `riscv64`. `riscv64-dev` and the development PR are not touched, and the development PR is never closed.

## CI on the clean head

When the rebuilt head has another tree than the candidate head, the controller, in the same pass, dispatches the project's required CI workflow on `riscv64`, unless a run already exists for the head, if it accepts `workflow_dispatch` and no job that writes would run on that dispatch (only a tag, a release, a boolean input that defaults to false, which the dispatch never passes, a test that the ref is a named branch other than `riscv64` in a workflow with no other trigger than `pull_request` and `push`, or a test of an owner other than the fork organization gates such a job; `handoff.dispatch_refusal`). A workflow it does not dispatch is recorded with the reason, and the tracking issue shows it when CI on the clean head waits for a human. It uses the token it minted for the push. Interrupted jobs are rerun.

When the clean head has the candidate head's tree, or differs from it only by the workflow files its `{debug}` commits change, the CI evidence of the candidate head counts as CI on the clean head. This is why the worker puts only `.github/workflows/*` changes in `{debug}` commits: a `{debug}` change to any other file leaves the clean head with a tree no CI ran on. A blocking CI failure on the clean head returns the contribution to development, with the failing evidence of the clean head recorded so the repair names the failing job. If the observed `riscv64` head is not the clean head, the contribution also returns to development. That head has no CI verdict, so the candidate head's evidence is kept. A `riscv64` that has moved, been deleted or been renamed when the package is about to be posted returns the contribution the same way, and no package is posted. The wait asks a human when that CI cannot run or does not complete within a bounded wait. When a `{debug}` commit changed another file and the required workflow cannot be dispatched, a resume asks again at once; `/upstreaming refresh` makes the plan again, so the change moves into a real commit.

## The submission package

The controller posts the package as one comment on the tracking issue, with the control App token of the controller job. It first looks for the comment by its hidden marker, so the package is posted once, and it reads the comment back before the package is recorded (`confirm_submission_package`). It opens with what to do and the prefilled pull request link, then the reviewed title and description; the evidence behind them is in a collapsed block. See [The submission package]({{ '/state-machine/engine/' | relative_url }}#the-submission-package) for its exact contents and the protections against stray mentions.

The authorized human opens the upstream pull request from `riscv64` under their own identity, at exactly that head. The controller verifies the pull request by observation. No command registers it.

## Retraction

`/upstreaming retract-pr revision=N head=<clean head>` withdraws the package and returns the contribution to development. It leaves `riscv64` as it is: the next submission replaces it.
