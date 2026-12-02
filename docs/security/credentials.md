---
title: Credentials
parent: Security Model
nav_order: 1
permalink: /security/credentials/
---

# Credentials
{: .no_toc }

No workflow holds a credential that can write an upstream repository, and no model holds a destination credential. A worker run's push job, which runs after the agent job, holds a token for one fork; what a prompt-injected worker can push with it is an [accepted risk]({{ '/security/agents/' | relative_url }}#the-push-of-a-worker-run). The Controller workflow creates the fork of a request itself, so its reconcile step holds the client ID and the private key of the forks' organization App while the policy is not `read_only`, and mints from them, in Python (`app_token.py`), a destination token that can create a repository in the forks' organization and one that can write the one fork; that is accepted, and the step runs trusted code of `main` only, with no model, and removes the key from its environment before it does anything else. This page lists every token the workflows mint, and when.

<details open markdown="block">
  <summary>Contents</summary>
  {: .text-delta }
1. TOC
{:toc}
</details>

## Secrets and Apps

Two GitHub Apps carry all write authority:

| App | Installed on | Used for |
|:----|:-------------|:---------|
| Control, `riseproject-dev` | All repositories of its owner; every token is scoped to this repository | Committing state, projecting it onto tracking issues, acknowledging commands, posting plan comments and the submission package, and launching workflows, the planner and worker runs among them. |
| Destination, `riseproject-upstreaming` | All repositories of the forks' organization; every token except the creation token is scoped to one fork | Creating and writing forks, development pull requests, and CI reruns. |

Their private keys and `ANTHROPIC_API_KEY` are organization secrets selected for this repository, and the App ids are organization variables. The repository has no secrets of its own, and no `GH_AW_*` secret may exist; the [repository audit]({{ '/operations/setup/' | relative_url }}#declared-settings-and-the-audit) fails on one. Workflows default to read-only permissions.

## Tokens by workflow

A mint of the Controller workflow that fails is tried once more, and a step reports the failure as an error annotation (a warning when the retry succeeds): the workflow `GITHUB_TOKEN` is never used in place of an App token, so a step that needs one either has it or fails. The two destination tokens of the provisioning are minted once by the reconcile step itself, with no second attempt in the run: a failed mint is reported as an error annotation and fails the controller run at that step, nothing is written to the fork, and the next run mints again. The two tokens of the `migrate` job are minted once too: a failed mint fails the job, the `reconcile` job does not run, and the next run mints again. Every App token is minted for one purpose, with the narrowest permissions and repositories that purpose needs. A destination token names exactly one fork. The workflows that mint one are launched with a `fork` input that only chooses their concurrency group, one per fork; each checks that it names the fork of the committed operation (or record) before it mints a token, and the token's repository still comes from the committed state, never from the input.

| Workflow and job | App | Repository | Permissions | Minted when |
|:-----------------|:----|:-----------|:------------|:------------|
| Controller, `acknowledge-command` | Control | This repository | `issues: write` | On every issue comment, before and separately from reconciliation. It adds an `eyes` reaction to an `/upstreaming` comment. |
| Controller, `migrate`: state commit | Control | This repository | `contents: write` | Only when the policy is not `read_only` and a migration rewrote a state file. Minted once: a failed mint fails the job. Environment `state`. |
| Controller, `migrate`: launch | Control | This repository | `contents: read`, `actions: write` | Only then, once the migration commit is published: it launches one follow-up controller run. Minted once: a failed mint fails the job. |
| Controller, `reconcile`: reads | Control | This repository | `contents: read`, `actions: read`, `issues: read` | On every reconcile run, before the first read: the runs, artifacts and jobs of the pipeline, the issues, and the commits. These are the permissions the job's `GITHUB_TOKEN` had; the token draws on the App installation's rate budget, not on the repository's `GITHUB_TOKEN`, which every planner and worker run shares for its own reads. It writes nothing. |
| Controller, `reconcile`: state commit | Control | This repository | `contents: write` | Only when the policy is not `read_only`, after state is staged. Environment `state`. |
| Controller, `reconcile`: projection | Control | This repository | `contents: read`, `issues: write` | On every reconcile run whose policy is not `read_only`, once the state commit step succeeds. It posts or edits the plan comments of recovered verified planning runs, marks command receipts complete, appends lifecycle entries to tracking issues, sets the status and the parked and abandoned labels of the tracking issues (`issue_status`, with API version 2026-03-10, the version the issue status field needs), and explains rejected commands. The status step writes only the status and the labels of the issues of this repository, and fails when the token could not be minted: the workflow token is never used in its place. A failure in any of these steps does not fail the run. |
| Controller, `reconcile`: launches | Control | This repository | `contents: read`, `actions: write` | On every reconcile run whose policy is not `read_only`. Once the state commit succeeded, it launches one planner or worker run for each task the commit launched (`task_launches` of the report), then development PR and handoff operations, and, after a state commit, one follow-up controller run. |
| Controller, `reconcile`: fork creation | Destination | The organization | `contents: read` and repository creation write | In the reconcile step, before the tick, when the policy is not `read_only`, a request in `queued.provisioning` is selected, and its fork is absent. It creates that one fork (`provisioning.create_or_reuse`). It stays in the memory of the Python process and is masked in the log. |
| Controller, `reconcile`: fork setup | Destination | The one fork | `contents`, `workflows`, `actions`, `administration`: write | In the reconcile step, before the tick, once the fork of the selected request exists and passed its identity checks. It sets the Actions settings, disables the inherited workflows that must not run, and creates `riscv64-dev` (`provisioning.initialize`). It stays in the memory of the Python process and is masked in the log. |
| Development PR | Destination | The one fork | `contents`, `workflows`, `pull-requests`, `actions`, `administration`: write | To create or discover the development PR, or to close and reopen the recorded one so its CI starts on the recorded head. Workflows write lets the ref point at a commit that changes `.github/workflows/*`. Contents write creates `riscv64-dev` at the recorded head and deletes the old branches when a contribution that developed on a branch of its own moves to it; the code writes no other ref. |
| Development PR, CI rerun | Destination | The one fork | `actions: write` | To rerun the interrupted jobs the collector recorded. |
| Worker, `push` | Destination | The one fork | `contents: write`, and `workflows: write` only when a commit of the series touches `.github/workflows/` | After the agent job ended, on a fresh runner, once the native Result is verified and the checks that need no token passed (`fork_push prepare`: the proposal against the trusted task and record, the final check against the branch head, the fork's identity, the unbundled commits). To push the worker's commits with a lease on the expected head and read the branch back, and to post the summary of its review loop on the pushed commit. The checks of the content run after the push, without a token. |
| Worker, `push`, feedback response | Destination | The one fork | `pull-requests: write` | After a push whose checks passed, of a task that carried review feedback, to reply to each feedback item and resolve the inline review threads (GraphQL `resolveReviewThread`). It is handed to that one step only, never to the agent, and a failure to mint or use it never fails the push. |
| Worker, `push`, rerun | Destination | The one fork | `actions: write` | For a `no_change` Result, to rerun the failed jobs for a failure not caused by the patch. |
| Planner, `notify` | Control | This repository | `contents: read`, `issues: write` | To post the plan comment, or edit the existing one in place. |
| Handoff, `upstream-branch` | Destination | The one fork | `contents`, `workflows`: write | To build the upstream branch. |
| Handoff, `upstream-branch`, CI | Destination | The one fork | `actions: write` | Only when the clean head needs its own CI dispatched. |
| Handoff, `submission-comment` | Control | This repository | `issues: write` | To post the submission package. |
| Handoff, `ci-rerun` | Destination | The one fork | `actions: write` | To rerun interrupted CI on the clean head. |
| Every `continuation` job | Control | This repository | `contents: read`, `actions: write` | To continue the controller. |
| Reproduction Image, `build-image` | `GITHUB_TOKEN` | This repository | `contents: read`, `packages: write` | Always; it pushes the reproduction image (and, on `main`, its build cache) to ghcr.io only outside pull requests. |
| Website, `deploy` | `GITHUB_TOKEN` | This repository | `contents: read`, `pull-requests: read`, `pages: write`, `id-token: write` | Always. |
| Website, `preview-comment` | `GITHUB_TOKEN` | This repository | `pull-requests: write` | To link a preview. |

Every handoff job mints its token only after checking that the state it checked out is the head of `main` and still runs the operation. See [The handoff operations]({{ '/state-machine/engine/' | relative_url }}#the-handoff-operations).

## What no workflow holds

- A credential that can write an upstream repository.
- A model credential or destination App credential in the Controller or Website workflows.
- An App private key, destination token, or package credential in pull-request validation, which is read-only.

## What the forks' organization must not hold

The forks live in the `riseproject-upstreaming` organization, where the destination App is installed. A worker run pushes commits that no check has read yet, and those commits can add or change a workflow of the fork, which then runs on the fork's own CI. The organization must therefore hold no Actions secrets, variables with secret values, or environments that a fork's workflow can read, and no other credential that fork CI can reach. This is an organization setting: the pipeline does not verify it automatically, and the [repository audit]({{ '/operations/setup/' | relative_url }}#declared-settings-and-the-audit) covers the control repository only. An operator checks it when the organization's settings change.

## Agents

The planner uses the scoped `GITHUB_TOKEN` and a server-enforced read-only GitHub MCP server. It has no control App private key, destination token, package credential, fork writer, or repository mutation tool.

The worker holds no destination credential either, nor do the review children it runs: the push token is minted in a separate job after the agent job ended. How each is isolated is on [Agent Isolation]({{ '/security/agents/' | relative_url }}).
