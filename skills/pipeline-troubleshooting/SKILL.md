---
name: pipeline-troubleshooting
description: Diagnose a stalled or failing porting-agent pipeline and fix it in the pipeline code so it heals itself. Use on a scheduled health check, when a contribution has not moved, when a controller, dispatcher, planner, worker or fork-writer run fails, or when a tracking issue shows something unexpected.
---

# Pipeline troubleshooting

You start with no memory. This file is everything a previous session learned. Read it whole before acting.

## Rules that are never broken

- **Fix the pipeline, never the resources it manages.** Never hand-edit `.state/`, never push to a fork, never edit a PR, issue, label or queue entry by hand. A stuck contribution is fixed by a code change that makes the controller heal it (a guard, a row, or a bounded and idempotent record migration with a time cutoff), then a replay that proves it.
- **The only manual action allowed is starting the controller:** `gh workflow run controller.yml --repo riseproject-dev/porting-agent --ref main`. Never start the dispatcher, a planner, a worker or a fork writer.
- **Never fall back to the workflow `GITHUB_TOKEN`** when an App token fails to mint or lacks a permission (AGENTS.md, CRITICAL).
- **Check facts before concluding.** Read the run log, the report and the record. Do not infer a cause from a state name.
- Follow AGENTS.md for every commit: docs in the same change, `known-gaps.md` accurate, one `SESSIONLOG.md` bullet, no U+2014, no AI mention or trailers, author `Ludovic Henry <git@ludovic.dev>`. Tests never read the live `.state` (a guard test enforces it).
- Before pushing, run the gates from `.github/workflows/validate.yml` (unittest, `python -m lifecycle check`, `python -m state validate`, ruff, `scripts/generate_state_machine_doc.py --check` with `PYTHONPATH=.`, `scripts/check_gh_aw.sh` with the pinned gh-aw, the settings audit, `scripts/dependencies/sync.py`, `scripts/gh-aw-compat/check.sh`). Never run tests under `git rebase -x`.

## Where the truth is

| What | Where |
|---|---|
| Lifecycle state of a contribution | `.state/contributions/<owner>--<repo>--<issue>.json` (`phase`, `activity`, `revision`, `active_task`, `pending_human_action`, `fork`, `budget`) |
| What happened and why | `.state/events/<id>/NNNNNNNN.json`, newest last; `details.reason` / `why` / `charged` |
| Fork and queue operations | `.state/operations/op-*.json` (`status`, `external_ids.launch_attempts`, `target`) |
| What the controller observed and decided in a run | artifact `porting-control-receipts` → `report.json` (`observation[]` with `ci.state` and `problems`, `dispatch_recovery`, `intake`, `requested_effects`): `gh run download <run> --repo riseproject-dev/porting-agent -n porting-control-receipts -D <dir>` |
| Rules and verbs | `lifecycle.py`; generated `docs/state-machine/table.md`; `docs/state-machine/engine.md`; `docs/operations/recovery.md` |
| A fork-writer receipt | artifact `porting-development-pr` / `porting-provisioning` / handoff → `outcome.json` (`base_ref`, `enabled_workflows`, `disabled_workflows`) |

This session's GitHub API reaches only `riseproject-dev/porting-agent`. For forks (`riseproject-upstreaming/*`) and upstreams use anonymous git: `git ls-remote https://github.com/<repo> 'refs/heads/*' 'refs/pull/*/head'`, or a blobless clone to read workflow files.

## Triage order

1. **Is the controller running and succeeding?** `gh api 'repos/riseproject-dev/porting-agent/actions/workflows/controller.yml/runs?per_page=100' --jq '.workflow_runs[]|select(.conclusion!="skipped")|"\(.id) \(.event) \(.conclusion) \(.created_at)"'`. A failed `reconcile` job blocks every contribution: read `gh run view <id> --log-failed` first. The schedule is `3-59/10` but GitHub often fires it hours apart; a gap alone is not a failure.
2. **For each contribution, what is it waiting for?** Read `phase.activity`, `pending_human_action`, the last events. A `waiting_human` with a pending action is the pipeline asking a person: confirm the reason is real, not a pipeline defect.
3. **Is the expected run there?** Worker, planner and dispatcher runs: `gh api 'repos/riseproject-dev/porting-agent/actions/workflows/<file>/runs?per_page=5'` with `dispatcher.lock.yml`, `planner.lock.yml`, `worker.lock.yml`, `dev-pr.yml`, `provision.yml`, `handoff.yml`, `publish-retry.yml`. Filter by workflow: the repository-wide run list is flooded by skipped controller runs. A run's claim is in its `activation` job log (`dedupe_key`).
4. **What did the last controller run see?** `report.json` from step 1's newest successful run.

## Known failure cases (current behaviour)

- **Controller fails on one contribution's API read.** A per-contribution read error that escapes fails the whole tick and freezes everything. Deleted tracking issues are handled (404/410 confirmed by a direct read withdraws the contribution). Any other per-contribution error must be scoped the same way.
- **CI never starts on a development PR.** `report.json` shows `ci.state: missing` with "no workflow run for this head". Causes:
  - the project's `pull_request.branches` filter does not match the PR base (the PR must go from `riscv64-dev` into the upstream base branch name);
  - the fork workflow was disabled by the safety check (`disabled_workflows` in the dev PR receipt; rule in `provisioning.workflow_problem`: writing jobs must be gated to tags, release, or a `workflow_dispatch`/boolean-false input).
  The controller asks a human after `HEAD_CI_START_HOURS` (2h).
- **CI `missing` with all jobs green** means a recorded contract names a job pattern no job matches; with no contract every executed job must pass.
- **Planner or worker Result rejected in `safe_outputs`.** Read the failed step log. `work-queue.finish.jsonl` missing plus `[DIFC-DENIED]` in the agent's gateway log means the MCP gateway blocked the claim finish (classified as a pipeline failure, `claim_finish.py`). `plan_gate` errors name the check.
- **Worker ends without a Result after finishing its work.** The agent log shows every `safeoutputs` and `work_queue` call failing with `fetch failed`, and the gateway stop step says `Gateway process ... is not running`: the gateway container was killed, typically by an agent Docker sweep. The `docker` shim of `pi-scrubbed` refuses to stop containers running when Pi started; the queue retries the task (`dispatch_recovery`, `queue_retry`).
- **Pre-agent step failure** (image resolve, tool install, task resolve) is a pipeline failure: held, relaunched free at backoff, released on a code change (`pipeline_failure.py`, `active_task.pipeline_free`).
- **Dispatch never claims.** Events `retry_dispatch`; read the dispatcher run log and `report.json` `dispatch_recovery`. Runner queue time is never charged. A full queue launches a free dispatcher and alerts after 2h. Queue Work with no record or an obsolete contract is cancelled by the dispatcher (`scripts/work_queue_retire.cjs`).
- **Fork writer fails with HTTP 403.** The App token for that workflow lacks a permission (creating a ref at a commit that changes `.github/workflows/*` needs `workflows: write`). Launches are charged `operation_launch` (limit 3) and then wait for a human.
- **Receipt not collected and operation relaunched.** Receipts are found from the repository artifact index (`scripts/artifact_index.sh`, `scripts/collect_receipts.sh`), not the lagging filtered run list.
- **A worker question** (`needs_clarification`) waits for a human with `answer_question`; it is never a rejection.
- **Budget exhausted by a pipeline defect.** After fixing the defect, refund the charges it caused with a bounded record migration (see the refund migrations in `engine.py`/`state.py` and their sections in `docs/operations/recovery.md`).

## Maintaining this skill

Every session that finds a failure case not described above must add it here, in the same commit as the pipeline fix. The bar is very high:

- Add only what a future session needs to recognise and diagnose the case: the symptom, where to see it, the mechanism that now handles it. One or two lines.
- Describe what **is**, never what was: no dates, incidents, contribution names, commit ids or "fixed in". If an entry becomes untrue, rewrite or remove it in the change that makes it untrue.
- Do not add a case that is a variant of an existing one; sharpen the existing line instead.
- Justify the addition in the commit message: what failed, why the existing text did not lead to the diagnosis.
