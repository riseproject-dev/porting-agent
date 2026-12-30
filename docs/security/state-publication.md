---
title: State Publication
parent: Security Model
nav_order: 3
permalink: /security/state-publication/
---

# State Publication
{: .no_toc }

## `.state/` is authority

Committed, schema-valid lifecycle state under `.state/` on `main` is authoritative. Tracking issues and the status page are projections. Publication uses plain fast-forward commits only.

## The controller sequence

Only Controller migration and tick jobs use the `state` environment. A one-shot migration publishes its validated migration commit first. Otherwise a tick reads the state, then for each tracking issue reads GitHub, performs permitted remote effects, dispatches durable tasks, and writes deterministic records into the checkout. It then builds one validated state commit from the changed files and pushes it. In `read_only` mode it logs intended writes but sends none.

A tick projects and launches only state that matches `origin/main`. Its state push starts the next controller run; the chain stops when no state changes but the saved answers of GitHub (`.state/github/`), which start no run. Projection failures are retried independently.

## How a commit is built and checked

`state_commit.build` uses a private index and changes only `.state/`, except that a migration may remove exactly its named one-shot migration files and retired state files. `state.validate_state_diff` checks the candidate against its trusted parent. Publication requires `read_only: false`.

## The task file of a task

Every requested task is committed as immutable task evidence with its history before dispatch. Dispatch inputs identify the contribution, task, revision, and evidence file. Trusted pre-agent and post-agent steps resolve the file at the run's commit and reject malformed, mismatched, or substituted inputs. A later state change cannot alter launched work.

## Moving `main`

Publication never force-pushes, merges, bypasses rulesets, or deletes state outside an allowed migration. If `main` moves, the publisher fetches the tip and rebases the commit on it only when neither state nor affected paths changed. It validates the rebased commit and retries boundedly. If state moved, it drops the commit, moves the checkout to the tip, and fails; a later tick recomputes the state. Rebases repeat publication only, never remote effects.

The tick and the migration push their own commit (`--push`), in the step that made it, and the checked-out branch then follows the commit that landed. The checkout moves only when its `HEAD` is the state commit and no change in the working tree is in the way.

## The ruleset

`protect-main-history` forbids force pushes and deletion and has no bypass actors. [Repository Setup]({{ '/operations/setup/' | relative_url }}) holds its declaration.

## After the commit

Issue entries, replies, and reactions follow state publication and are repaired idempotently by later ticks. See [Recovery and Retries]({{ '/operations/recovery/' | relative_url }}#repairing-tracking-issue-output).
