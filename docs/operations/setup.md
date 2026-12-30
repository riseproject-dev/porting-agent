---
title: Repository Setup
parent: Operations
nav_order: 1
permalink: /operations/setup/
---

# Repository Setup
{: .no_toc }

Reviewed repository settings are declared in `.github/repository-settings.json`. `scripts/audit_repository_settings.py` compares a normalized snapshot with that declaration and validates labels against `.github/labels.yml`.

## Declared settings and the audit

Use the fixture snapshot for deterministic local tests. `--live riseproject-dev/porting-agent` performs a read-only check for forbidden `GH_AW_*` secrets in repository, organization, and environment listings. These names can override agent token selection, so they are forbidden in declarations, snapshots, and live settings. The live audit does not validate all remote settings.

## Bootstrap resources

| Resource | Required state |
|:--|:--|
| Labels | `upstreaming-request`, `upstreaming-parked`, and `upstreaming-abandoned`, declared with colors and descriptions. |
| Issue and project status | GitHub issue-status preview and organization project `Porting Agent`, with the status options `Todo`, `In Development`, `Waiting for Human`, `Ready to Submit`, `Waiting for Submission`, `In Review`, `Done` and `Parked`, and control-App access. The controller owns status updates. |
| Actions and branch protection | Pages through Actions with HTTPS, read-only default workflow permissions, squash-only merges, and the `protect-main-history` ruleset. |
| Environments | `state`, `publish`, and `github-pages`, restricted to `main` as declared. |
| Apps and secrets | Control and destination App private keys as selected organization secrets; App identifiers as organization variables; no repository secrets or variables. |
| RISE RISC-V Runners | The `rise-risc-v-runners-mcp` GitHub App installed on this repository, which is what lets the Planner and the Worker get a token of that service. It requests no permission. |
| Google Cloud | Workload identity restricted to Planner and Worker workflows on `main`, with the service account permissions needed for Vertex AI. |
| Fork organization | No Actions secrets, secret-valued variables, environments, or other credentials reachable by fork CI. Operators must maintain this separately. |

The website Actions policy is declared here and maintained with `scripts/website_actions_policy.sh`; see [Website]({{ '/operations/website/' | relative_url }}#actions-policy). The full credential boundary is in [Credentials]({{ '/security/credentials/' | relative_url }}).

## The canonical request

Issue [#1](https://github.com/riseproject-dev/porting-agent/issues/1) is the reviewed `ciso8601` request. Its frozen input and receipt are in `tests/fixtures/ciso8601-request.json`; intake accepts it only when its id, title, and body match that fixture exactly. Local validation performs no remote write.
