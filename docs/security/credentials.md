---
title: Credentials
parent: Security Model
nav_order: 1
permalink: /security/credentials/
---

# Credentials
{: .no_toc }

No workflow holds a credential that can write an upstream repository, and no model holds a destination credential. A worker run's push job, which runs after the agent job, holds a token for one fork; what a prompt-injected worker can push with it is an [accepted risk]({{ '/security/agents/' | relative_url }}#the-push-of-a-worker-run). The Controller workflow makes every other remote effect itself: it creates the fork of a request, opens its development pull request, starts or reruns CI on a head, writes the upstream branch, and posts the submission package. Its reconcile step therefore holds the client ID and the private key of the forks' organization App while the policy is not `read_only`, and mints from them, in Python (`pipeline/app_token.py`), a destination token that can create a repository in the forks' organization and tokens that can write one fork each; that is accepted, and the step runs trusted code of `main` only, with no model, and removes the key from its environment before it does anything else. This page lists every token the workflows mint, and when.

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
| Control, `riseproject-dev` | All repositories of its owner, with organization projects write; every token is scoped to this repository | Committing state, projecting it onto tracking issues and the organization project "Porting Agent", acknowledging commands, posting plan comments and the submission package, and launching workflows, the planner and worker runs among them. |
| Destination, `riseproject-upstreaming` | All repositories of the forks' organization; every token except the creation token is scoped to one fork | Creating and writing forks, development pull requests, the upstream branch, and CI starts and reruns. |

Their private keys are organization secrets selected for this repository, and the App ids are organization variables. The planner and worker reach Gemini on Vertex AI without a secret: the API proxy of their agent job mints a short-lived token of the Google Cloud service account `rise-porting-agent@rise-porting-agent.iam.gserviceaccount.com` from the job's OIDC token (see [Agent Isolation]({{ '/security/agents/' | relative_url }}#provider-credentials)). The repository has no secrets of its own, and no `GH_AW_*` secret may exist; the [repository audit]({{ '/operations/setup/' | relative_url }}#declared-settings-and-the-audit) fails on one. Workflows default to read-only permissions.

## Tokens by workflow

Each job of the Controller workflow mints one control token, once, and every step of the job that needs a token uses it: the controller runs only trusted code of `main` and no model, so one token serves all its steps. A failed mint fails the job, and the next run mints again: the workflow `GITHUB_TOKEN` is never used in place of an App token, so a step that needs one either has it or fails. The destination tokens are minted by the reconcile step itself, each once, just before the call that needs it, with no second attempt in the run: a failed mint is reported as an error annotation. In the provisioning pass it fails the controller run at that step, nothing is committed, and the next run mints again; for any other effect it fails that effect of that contribution, as a failed GitHub call, and the run goes on. Outside the Controller workflow, every App token is minted for one purpose, with the narrowest permissions and repositories that purpose needs. A destination token names exactly one fork.

| Workflow and job | App | Repository | Permissions | Minted when |
|:-----------------|:----|:-----------|:------------|:------------|
| Controller, `acknowledge-command` | Control | This repository | `issues: write` | On every issue comment, before and separately from reconciliation. It adds an `eyes` reaction to an `/upstreaming` comment. |
| Controller, `migrate` | Control | This repository | `contents: write`, `actions: write` | Only when the policy is not `read_only` and a migration rewrote a state file. It publishes the migration commit, then launches one follow-up controller run. Minted once: a failed mint fails the job. Environment `state`. |
| Controller, `reconcile` | Control | This repository | `contents`, `actions`, `issues`: write when the policy is not `read_only`, read otherwise; `organization_projects`: write when the policy is not `read_only`, not requested otherwise | On every reconcile run, before the first read, and used by every step of the job. It reads the runs, artifacts and jobs of the pipeline, the issues, and the commits, drawing on the App installation's rate budget, not on the repository's `GITHUB_TOKEN`, which every planner and worker run shares for its own reads. When the policy is not `read_only`, the tick posts the submission package of a contribution on its tracking issue with it; on state that is already on `origin/main`, it marks command receipts complete, appends lifecycle entries to tracking issues, sets the status, the parked and abandoned labels and the links footer of the description of the tracking issues (`issue_status`, with API version 2026-03-10, the version the issue status field needs) and their status in the organization project "Porting Agent", and explains rejected commands, a failure in any of these not failing the run; it launches one planner or worker run for each task it selects (`task_launches` of the report) and posts or edits the plan comments of recovered verified planning runs; and the step after the tick pushes its state commit (environment `state`), which starts the next controller run. Minted once: a failed mint fails the job. |
| Controller, `reconcile`: fork creation | Destination | The organization | `contents: read` and repository creation write | In the reconcile step, before the tick, when the policy is not `read_only`, a request in `queued.provisioning` is selected, and its fork is absent. It creates that one fork (`provisioning.create_or_reuse`). It stays in the memory of the Python process and is masked in the log. |
| Controller, `reconcile`: fork setup | Destination | The one fork | `contents`, `workflows`, `actions`, `administration`: write | In the reconcile step, before the tick, once the fork of the selected request exists and passed its identity checks. It sets the Actions settings, disables the inherited workflows that must not run, and creates `riscv64-dev` (`provisioning.initialize`). It stays in the memory of the Python process and is masked in the log. |
| Controller, `reconcile`: effects | Destination | The one fork | `contents`, `workflows`, `pull_requests`, `actions`: write (`effects.FORK_PERMISSIONS`) | In the reconcile step, before the tick, when the policy is not `read_only`: one token per effect, minted just before the first write of that effect, and none when the effect finds everything in place. It opens or adopts the development PR and configures the inherited workflows, closes and reopens the recorded PR so its CI starts, reruns the interrupted jobs the observation recorded, or pushes the upstream branch under an exact-head lease and dispatches CI on its clean head. Workflows write lets a ref point at a commit that changes `.github/workflows/*`. Contents write also creates `riscv64-dev` at the recorded head and deletes the old branches when a contribution that developed on a branch of its own moves to it; the code writes no other ref. The series of the upstream branch is rebuilt and checked before the mint, with no credential in the process. The token stays in the memory of the Python process. |
| Worker, `push` | Destination | The one fork | `contents: write`, and `workflows: write` only when a commit of the series touches `.github/workflows/` (the Git Data API, which creates the signed commits, requires it for such a tree as `git push` does) | After the agent job ended, on a fresh runner, once the native Result is verified and the checks that need no token passed (`fork_push prepare`: the proposal against the trusted task and record, the final check against the branch head, the fork's identity, the unbundled commits). To push the worker's commits with a lease on the expected head and read the branch back, and to post the summary of its review loop on the pushed commit. The checks of the content run after the push, without a token. |
| Worker, `push`, feedback response | Destination | The one fork | `pull-requests: write` | After a push whose checks passed, of a task that carried review feedback, to reply to each feedback item and resolve the inline review threads (GraphQL `resolveReviewThread`), and for a Result that only answers the questions its task carried, to reply to each one on the unchanged head. It is handed to that one step only, never to the agent, and a failure to mint or use it never fails the push. |
| Worker, `push`, rerun | Destination | The one fork | `actions: write` | For a `no_change` Result, to rerun the failed jobs for a failure not caused by the patch. |
| Planner, `notify` | Control | This repository | `contents: read`, `issues: write` | To post the plan comment, or edit the existing one in place. |
| Planner and Worker, `continuation` | Control | This repository | `contents: read`, `actions: write` | To continue the controller. |
| Reproduction Image, `build-image` | `GITHUB_TOKEN` | This repository | `contents: read`, `packages: write` | Always; it pushes the reproduction image (and, on `main`, its build cache) to ghcr.io only outside pull requests. |
| Website, `deploy` | `GITHUB_TOKEN` | This repository | `contents: read`, `pull-requests: read`, `pages: write`, `id-token: write` | Always. |
| Website, `preview-comment` | `GITHUB_TOKEN` | This repository | `pull-requests: write` | To link a preview. |

Every effect of the controller reads first, writes only what is absent, and reads back. See [Remote effects]({{ '/state-machine/engine/' | relative_url }}#remote-effects) and [The handoff effects]({{ '/state-machine/engine/' | relative_url }}#the-handoff-effects).

## What no workflow holds

- A credential that can write an upstream repository.
- A model credential in the Controller or Website workflows, or a destination App credential in the Website workflow.
- An App private key, destination token, or package credential in pull-request validation, which is read-only.

## What the forks' organization must not hold

The forks live in the `riseproject-upstreaming` organization, where the destination App is installed. A worker run pushes commits that no check has read yet, and those commits can add or change a workflow of the fork, which then runs on the fork's own CI. The organization must therefore hold no Actions secrets, variables with secret values, or environments that a fork's workflow can read, and no other credential that fork CI can reach. This is an organization setting: the pipeline does not verify it automatically, and the [repository audit]({{ '/operations/setup/' | relative_url }}#declared-settings-and-the-audit) covers the control repository only. An operator checks it when the organization's settings change.

## Agents

The planner uses the scoped `GITHUB_TOKEN` and a server-enforced read-only GitHub MCP server. It has no control App private key, destination token, package credential, fork writer, or repository mutation tool.

The worker holds no destination credential either, nor do the review children it runs: the push token is minted in a separate job after the agent job ended. How each is isolated is on [Agent Isolation]({{ '/security/agents/' | relative_url }}).
