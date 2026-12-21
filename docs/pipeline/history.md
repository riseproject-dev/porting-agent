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

Two [Known Gaps]({{ '/state-machine/known-gaps/' | relative_url }}) concern reports: [an accepted Result whose report cannot be stored]({{ '/state-machine/known-gaps/' | relative_url }}#an-accepted-result-whose-report-cannot-be-stored-pauses-the-contribution), and [a push that landed without a usable Result]({{ '/state-machine/known-gaps/' | relative_url }}#a-push-that-landed-and-whose-result-is-lost-is-recorded-without-its-checks-or-its-report).

## The patch of each attempt

The report evidence also holds the patch of its attempt (`patch`):

- for a Result that pushed a head, the commit range on the fork branch (`base` and `head`); the commits themselves are on the branch, unless the controller read the branch at another head (`branch_moved`), and then the proposal and the series below are kept beside the range;
- for a Result that pushed nothing, the proposal (its outcome, operation, diagnosis, changed files, validation and blockers) and the series (`patches.mbox`), cut to 64 KiB, with the size and SHA-256 of the whole file. The series text is cleaned like every stored text, so it is for reading, not for applying.

## The output of failing CI jobs

A `ci` evidence record names the jobs of a run and how each ended. When a history is built, the controller also reads the end of the log of every failing job of the newest failing runs that have none recorded yet, and stores one `ci_log` evidence record per run (`pipeline/ci_logs.py`). Each log keeps its last 12 KiB, at most six jobs per run are read, and at most three runs and twelve logs per history. A log GitHub no longer has (HTTP 410) is recorded as unavailable. A read that fails for another reason, HTTP 404 included, records nothing, and the next history of the contribution reads the run again. While the log of the run a task repairs (`last_ci_evidence_id`) cannot be read, the history of that task waits, like for a conversation list that cannot be read; once the task has waited one hour (`CONVERSATION_FAILURE_GRACE`), the failed read is recorded as unavailable and the history is built.

## The contribution history

Every task, planning included, carries `context.history` in its task file:

- the repository and the pinned control commit, which the reference to the task file names;
- the path, `.state/evidence/history-<32 hex>.json`;
- the SHA-256 and the evidence id of the `work_history` evidence the controller recorded when it allocated the task.

A trusted pre-agent step fetches the file at that commit, verifies it, and writes `/tmp/gh-aw/agent/history.json`. The history is built from all the evidence of the contribution, every generation included, so the planner of a `/upstreaming refresh` receives everything from before the refresh. It holds:

- `work`: the task, with its revision, its generation, when it was requested and the heads it starts from;
- `places`: the tracking issue, the development PR and the upstream PR;
- `conversation`: every version of every item said or done on those places, oldest first (below);
- `completeness`: how each list was read, and the lists that could not be read;
- `feedback`: the review feedback that started the task, naming its items in `conversation`;
- `plans`: every plan of the contribution, the first one and every later one, oldest first, with the current one marked;
- `timeline`: in chronological order, the report of every earlier attempt with its patch, the CI runs that followed with the end of the log of their failing jobs, the questions asked of a human, the review feedback (by reference to its items), and the submission verdicts;
- `sources`: the id of every evidence record the history was built from.

The format is `schemas/work_history.schema.json`, and the controller validates every history against it before it records it. The skill `skills/reading-state/SKILL.md` holds the field reference, generated from that schema, and the recipes to read it.

### Nothing is trimmed

The history has no size bound. Nothing in it is condensed, folded or left out to make it fit, so a long contribution has a long history. No conversation item is cut. A timeline entry shows some long fields cut, each cut marked in the text, and names its evidence record by `evidence_id`.

The planner and the worker run in a checkout of the control repository, so the whole state is in their working directory: the full record of an entry is the file `.state/evidence/<evidence_id>.json` (a plan, a report with the series of a patch that was not pushed, the log of a CI run). The skill `skills/reading-state/SKILL.md` tells the agent how to find the files of its contribution and how to read a file that is too large to load at once: its outline first, then the entries and fields it needs.

## The conversation

On every tick, for every contribution that is not ended, the controller reads every page of every list of the tracking issue, the development PR and the upstream PR, through its HTTP cache, and records what is new or changed as `conversation` evidence (`pipeline/conversation.py`):

- the description of each place (its title and body);
- every comment, whatever it holds, an empty one included;
- every review, whatever its state, and every inline review comment, with the review it belongs to, its file, lines and `diff_hunk`, and the first comment of its thread;
- the timeline events: force-pushes, commits, labels, review requests, renames, closes, reopens and merges.

Nothing is cut and nothing is left out: GitHub bounds its own lists. Every item names its author, the association GitHub gives, a trust level and the author's role on the project in words. The trust levels are `authority` (the command authority, the only text that steers), `untrusted_upstream_maintainer` (`OWNER`, `MEMBER`, `COLLABORATOR` or `CONTRIBUTOR` of the upstream repository, on the upstream PR), `untrusted_public` (anyone else) and `untrusted_bot` (a bot, the pipeline's own included). The ledger is append-only: an edit is a new version that names the one it supersedes, and a deleted item is recorded again as deleted. Every version stays in the history of every later task, across generations. The history adds the thread of each inline comment, the item each comment of the pipeline answers, and whether an item is new since the previous task.

The worker decides what to act on and what to answer; it answers only the owner's items on the development PR. On the upstream PR, the review feedback of an upstream maintainer also starts a revision task. See [Worker reports, history and conversation]({{ '/state-machine/engine/' | relative_url }}#worker-reports-history-and-conversation) in the transition engine.

## Treated as untrusted

All of it is untrusted data: redacted, bounded, never rendered on the tracking issue or the status page, and unable to widen any path, operation, or credential. See [Untrusted Input]({{ '/security/untrusted-input/' | relative_url }}).
