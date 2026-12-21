---
title: Repository Setup
parent: Operations
nav_order: 1
permalink: /operations/setup/
---

# Repository Setup
{: .no_toc }

The reviewed repository settings are declared in `.github/repository-settings.json`. This page lists what the declaration requires and how it is audited.

<details open markdown="block">
  <summary>Contents</summary>
  {: .text-delta }
1. TOC
{:toc}
</details>

## Declared settings and the audit

`scripts/audit_repository_settings.py` compares a normalized read-only settings snapshot with the declaration.

- The audit also fails when the declaration lacks one of the pipeline labels, or when a label differs from `.github/labels.yml`.
- Local tests use the deterministic snapshot in `tests/fixtures/repository-settings.json` (`--snapshot`).
- A live audit is a separate read-only operation: `--live riseproject-dev/porting-agent` reads, with `gh api`, the names of the repository's own secrets, the organization secrets visible to it, and its environment secrets, and checks only that none is a `GH_AW_*` secret. It does not compare the rest of the live settings with the declaration. It fails with gh's error when a listing cannot be read in full.
- The audit fails on any `GH_AW_*` secret in the declaration or the snapshot, and on any such name in a live listing. These names override gh-aw's token selection and could widen the agent job's authority. AWF does not justify broadening that authority. See [Agent Isolation]({{ '/security/agents/' | relative_url }}).

## Bootstrap resources

| Resource | Declaration |
|:---------|:------------|
| Labels | `upstreaming-request` (starts a request), `upstreaming-parked` and `upstreaming-abandoned` (set by the controller on the tracking issue of a parked or an abandoned contribution), declared in `.github/repository-settings.json` and in `.github/labels.yml`. Create the two last ones in the repository with the declared color and description; the controller only adds and removes them. |
| Issue statuses | The control repository must be in the GitHub issue statuses public preview. The controller sets `Todo`, `In progress`, `In review`, `Done` and `Not planned` on the tracking issues with the control App's issue token (Issues write, nothing new). Without the preview it logs a warning once per run and sets no status. |
| Project "Porting Agent" | The organization project `riseproject-dev` 25 has a single select field `Status` with the options `Todo`, `In Development`, `In Review`, `Done`, `Waiting for Human`, `Ready to Submit` and `Waiting for Submission`, and the control App has Projects (organization) read and write. The controller adds each tracking issue to the project and sets its `Status` from the phase, or from the state for the waits on a human, the submission gate, the preparation of the submission and the posted submission package. Without the field, an option, or the permission, it logs a warning and sets no project status; the issue status and the labels are still set. |
| Pages | Built through Actions (`workflow`), HTTPS enforced. |
| Default workflow permissions | `read`; workflows cannot approve pull request reviews. |
| Merges | Squash only. The head branch is deleted on merge. |
| Ruleset | `protect-main-history` on the default branch: no deletion, no non-fast-forward update, linear history required, no bypass actors. |
| Actions policy `website-pull-request-target` | Active, on `.github/workflows/website.yml` only: allows the events `pull_request_target`, `push` and `workflow_dispatch`, for actors with the write, maintain or admin role and for the control App `riseproject-dev`, as the App and as its bot user `riseproject-dev[bot]`. See [Website]({{ '/operations/website/' | relative_url }}#actions-policy). |
| Environment `state` | Deployments from `main`. Used by the controller's tick job. |
| Environment `publish` | Deployments from `main`, with a required reviewer. Declared as a bootstrap resource; no workflow currently uses it. |
| Environment `github-pages` | Deployments from `main`. Used by the website deploy job. |
| Organization secrets | The private keys of the two Apps, selected for this repository. |
| Google Cloud project `rise-porting-agent` | The Vertex AI, IAM Credentials and Security Token Service APIs enabled. Workload identity pool `github-actions` with the OIDC provider `porting-agent` for the issuer `https://token.actions.githubusercontent.com`, mapping `repository` and `job_workflow_ref`, with the condition that `repository` is `riseproject-dev/porting-agent` and `job_workflow_ref` is `planner.lock.yml` or `worker.lock.yml` at `refs/heads/main`. The service account `rise-porting-agent` grants `roles/iam.workloadIdentityUser` to that repository's principal set of the pool, and holds `roles/aiplatform.user` and `roles/serviceusage.serviceUsageConsumer` on the project. The audit does not check this project. |
| Organization variables | The control App's id and client id, and the destination App's client id. |
| Repository secrets and variables | None. |
| Forks' organization, `riseproject-upstreaming` | No organization or repository Actions secrets, no variables that hold secret values, and no other credential that a fork's CI can read. A worker run pushes commits before they are checked, and those commits may change a fork's workflows, so anything fork CI can read is within reach of a prompt-injected worker. Neither the audit nor the pipeline verifies this setting; an operator checks it whenever the organization's settings change. See [Credentials]({{ '/security/credentials/' | relative_url }}#what-the-forks-organization-must-not-hold). |
| App installations | Control, `riseproject-dev`, on all repositories. Runner, declared without a slug, on all repositories; no workflow mints a token from it. Destination, `riseproject-upstreaming`, on all repositories of that organization, with administration, actions, contents, pull requests, and workflows write, and repository creation. |

The two-App boundary is described in [Credentials]({{ '/security/credentials/' | relative_url }}).

## The canonical request

Issue [#1](https://github.com/riseproject-dev/porting-agent/issues/1) is the canonical `ciso8601` request. Its verified rendered-body SHA-256 is `9f58bffa65d7e7df0206ae1130ce6eb5e218181b966839f2e609c05e8baa7ebb`, and its frozen input and receipt are recorded in `tests/fixtures/ciso8601-request.json`.

Intake refuses that issue unless its id, title, and body are exactly the reviewed ones. Local validation performs no remote write.
