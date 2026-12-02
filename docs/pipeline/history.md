---
title: Reports and History
parent: Pipeline
nav_order: 6
permalink: /pipeline/history/
---

# Reports and History
{: .no_toc }

Each worker reports what it attempted, and every task, planning included, receives everything known about the earlier attempts of its contribution: the plans, the reports, the patches, the output of the failing tests, and what the owner wrote. A task starts from what was already tried instead of from nothing.

<details open markdown="block">
  <summary>Contents</summary>
  {: .text-delta }
1. TOC
{:toc}
</details>

## The worker report

Every patch, repair, revision, and submission rewrite task also uploads `report.json` in its `porting-out` artifact. It follows `schemas/worker_report.schema.json` and is at most 32 KiB. It records:

- what the worker attempted and why;
- each approach and its outcome;
- what failed, with its evidence;
- what remains open;
- the verification done;
- for a task that delivers a series (a patch, repair, revision, or passing rewrite), the review loop it ran (`review_loop`): the rounds, the SHA-256 of the series each round reviewed, why it stopped, and every finding with what became of it.

## When a report is required

The worker gate and the submission checks (`--report`) require the report whenever the task carries `context.history` or the Result delivers a series (a patch, or a passing rewrite). A delivered series is accepted only when its report records a review loop whose last round reviewed exactly that series and left no P0 finding open (see [The review loop]({{ '/pipeline/development/' | relative_url }}#the-review-loop)). It must name the contribution, revision, task, and the digest of the history the task carried. The push job of the worker run passes it on in `porting-publication`.

## How reports are stored

The reconciler stores the report of every Result it folds as `worker_report` evidence, whatever became of the attempt:

- A Result accepted by a success row keeps its report, and the reconciler checks the bytes of the file as the gate did. A success Result of a task that carries a history, whose report cannot be stored, pauses that one contribution (`pause_on_processing_error`, naming the task and the reason) instead of being folded without it. It never stops the tick for the others.
- A Result that was not accepted keeps its report too: a pushed head a check rejected, a proposal rejected before any push, a stale or blocked one, a question for a human, a Result that is not usable, a failed submission rewrite, and a Result that arrives after the record left its task. The evidence names how the attempt ended (`result_status`) and the stage and reason it was not accepted (`check`). Nothing accepted such a report, so one that is missing or invalid is replaced by a line that says so, and never keeps the row from being taken.
- A rejected plan is recorded the same way: the planner writes no report, so the evidence holds the reason of the rejection and names the rejected plan.

A run that ends without any Result (it crashed or timed out) leaves no report; its event in the ledger says so.

Two [Known Gaps]({{ '/state-machine/known-gaps/' | relative_url }}) concern reports: [an accepted Result whose report cannot be stored]({{ '/state-machine/known-gaps/' | relative_url }}#an-accepted-result-whose-report-cannot-be-stored-pauses-the-contribution), and [a push that landed without a usable Result]({{ '/state-machine/known-gaps/' | relative_url }}#a-push-that-landed-without-a-usable-result-leaves-an-unchecked-head-and-no-report).

## The patch of each attempt

The report evidence also holds the patch of its attempt (`patch`):

- for a Result that pushed a head, the commit range on the fork branch (`base` and `head`); the commits themselves are on the branch, unless the controller read the branch at another head (`branch_moved`);
- for a Result that pushed nothing, the proposal (its outcome, operation, diagnosis, changed files, validation and blockers) and the series (`patches.mbox`), cut to 64 KiB, with the size and SHA-256 of the whole file. The series text is cleaned like every stored text, so it is for reading, not for applying.

## The output of failing CI jobs

A `ci` evidence record names the jobs of a run and how each ended. When a history is built, the controller also reads the end of the log of every failing job of the newest failing runs that have none recorded yet, and stores one `ci_log` evidence record per run (`ci_logs.py`). Each log keeps its last 12 KiB, at most six jobs per run are read, and at most three runs and twelve logs per history. A log GitHub no longer has is recorded as unavailable. A read that fails for another reason records nothing, and the next history of the contribution reads the run again.

## The contribution history

Every task, planning included, carries `context.history` in its task file:

- the repository and the pinned control commit, which the reference to the task file names;
- the path, `.state/evidence/history-<32 hex>.json`;
- the SHA-256 and the evidence id of the `work_history` evidence the controller recorded when it allocated the task.

A trusted pre-agent step fetches the file at that commit, verifies it, and writes `/tmp/gh-aw/agent/history.json`. The history is built from all the evidence of the contribution, every generation included, so the planner of a `/upstreaming refresh` receives everything from before the refresh. It holds:

- `steering`: the owner's steering (below);
- `plans`: every plan of the contribution, the first one and every later one, oldest first, with the current one marked;
- `timeline`: in chronological order, the report of every earlier attempt with its patch, the CI runs that followed with the end of the log of their failing jobs, the questions asked of a human, the review feedback, and the submission verdicts;
- `files`: the evidence delivered in full beside the document.

### The files of a history

The document is bounded (128 KiB), and plans alone are larger than that. So the history lists, in `files`, the evidence the task receives whole: every plan, every worker report (with the patch of its attempt), and the newest 30 log records. Each entry names the evidence id, its kind, and the SHA-256 of the committed file. The same pre-agent step (`task_file.py history-files`) takes each file from the checkout of the control repository when it is there with that digest, else fetches it at the pinned commit, checks it against its digest, its id, its kind and the contribution, and writes it to `/tmp/gh-aw/agent/history/<evidence_id>.json`, with an `index.json`.

### What is trimmed, and in which order

A history that does not fit its bound is condensed in a fixed order, and everything left out is counted:

1. the logs shown in the timeline, the oldest first (their files stay listed);
2. the older timeline entries, which take a short form and are then folded into a count;
3. the oldest steering beyond a reserve of 32 KiB;
4. last, the newest report and the report of the head CI ran on.

Only logs ever leave the list of files, the oldest first (`files_not_listed`). The file of a plan or of a report is never left out, so a task always receives every plan and every report in full, however short their entries in the timeline are.

## Steering

Steering is the `human_steering` evidence of:

- the tracking issue description edits and comments;
- the development and upstream PR reviews and comments;

by accounts in the command authority. Every comment of such an account on the tracking issue is recorded, commands included, and stays in the history of every later task, across generations. Nothing is left out except by a size bound, and what a bound leaves out is counted: a comment keeps its first 8000 characters, a list is read up to its newest 500 items, and the oldest steering of a history over its bound is cut short, then folded into a count. The reviews of upstream maintainers are included as feedback. See [Worker reports, history and steering]({{ '/state-machine/engine/' | relative_url }}#worker-reports-history-and-steering) in the transition engine.

## Treated as untrusted

All of it is untrusted data: redacted, bounded, never rendered on the tracking issue or the status page, and unable to widen any path, operation, or credential. See [Untrusted Input]({{ '/security/untrusted-input/' | relative_url }}).
