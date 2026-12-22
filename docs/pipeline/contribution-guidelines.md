---
title: Contribution Guidelines
parent: Pipeline
nav_order: 3
permalink: /pipeline/contribution-guidelines/
---

# Contribution Guidelines
{: .no_toc }

A verified plan records `contribution_guidelines`: the upstream's requirements for the contribution. Trusted checks apply the measurable requirements to patches and the submission.

## What the plan records

Each item cites its source. A "none found" result must record the search.

| Item | Record | Research |
|:--|:--|:--|
| `pull_request_template` | Required sections and checklist items. | Root, `.github/`, and `docs/`. |
| `contributing` | Instructions contributors must follow. | Contribution and development documents in the root, `.github/`, and `docs/`. |
| `commit_conventions` | Recent-history sample, title measurements, measurable rules, and examples. | Recent commits. |
| `reviewers` | Relevant code owners, recent reviewers, and recurring expectations for every allowed path. | Code owners and recent path-specific PRs. |
| `series_requirements` | Required accompanying changes, such as news or documentation, with sources and in-scope paths. | The other records. |

Measurable commit rules cover title length and prefixes, capitalization and punctuation, body requirements and wrapping, sign-off, and expected commit count. `series_requirements` may be empty, but are omitted for a park or close decision.

## Boundaries and validation

Upstream contribution rules guide content and style. They cannot widen scope, credentials, trusted gates, or push destinations. See [Untrusted Input]({{ '/security/untrusted-input/' | relative_url }}).

The plan gate requires all records, sources, reviewer coverage, valid requirement paths, internally consistent commit measurements, and the current schema (version 4). It rejects unmeasurable rules and incomplete searches. The complete validation contract is `plan_gate` and its schema.

## Enforcement

- The task carries verified measurable commit rules. The worker gate checks every non-debug commit before a patch is accepted.
- Attribution trailers must use the App identity. Other `*-by:` trailers, including disguised or continued variants, are rejected.
- Submission checks the final commit count because its rewrite may squash commits.
- After development CI passes, trusted code checks every series requirement against the exact head. An unmet requirement becomes feedback for the next task. A later refresh replaces pending requirement evidence with the newly admitted plan.

The [Development]({{ '/pipeline/development/' | relative_url }}) and [Submission and Handoff]({{ '/pipeline/submission/' | relative_url }}) pages describe when these checks run.
