---
title: Development
parent: Pipeline
nav_order: 4
permalink: /pipeline/development/
---

# Development
{: .no_toc }

Development turns a verified plan into a patch that passes CI on the fork. The worker model proposes; trusted workflows provision, verify, publish, and observe.

<details open markdown="block">
  <summary>Contents</summary>
  {: .text-delta }
1. TOC
{:toc}
</details>

## Fork provisioning

`provision.yml` creates or verifies the contribution's fork in `riseproject-upstreaming` with two separate tokens:

1. A creation-only token, minted only when the fork is absent.
2. A token for the one fork, with Administration, Actions, Contents, and Workflows write.

It initializes the exact `riscv64-dev` base from the frozen base, and verifies the fork's parent, the repository ids, the settings, workflow registration, and that base. A repository at the fork's name that is not a fork of the upstream, including a fork of another repository of the upstream's fork network (GitHub allows one fork per network in the organization), is never reused: provisioning stops and the tracking issue explains the clash to a human. A definite failure uploads a failure receipt that sends the contribution to a human at once.

## The worker

`worker.md` runs once per task, launched by the controller with a plain `workflow_dispatch`, and runs uncredentialed. A trusted pre-agent step resolves its task from the dispatch inputs with `python3 task_file.py resolve`. It uses:

- a normalized generated lock;
- pinned QEMU and an optional pinned `gh-act`;
- `rg` (ripgrep 14.1.1) and `fd` (10.2.0), upstream static release binaries checked against pinned SHA-256 values, which the `grep` and `find` tools of the agent and its reviewers run (Pi does not download them offline);
- a read back of the immutable plan;
- direct build and test reproduction in the [reproduction image]({{ '/operations/reproduction-image/' | relative_url }});
- the review loop of its patch;
- bounded proposal evidence.

The worker holds no destination credential and cannot push. See [Agent Isolation]({{ '/security/agents/' | relative_url }}).

## The review loop

The worker reviews its own patch before trusted code publishes it, in the same run, with a review loop that its prompt describes and that runs on the `subagent` tool of `pi-subagents`. Development, review and fixes are one workflow; there is no separate review task and no unpublished patch.

Once the series is committed and validated in the image, the worker runs the loop its prompt describes. The worker is the controller and the only decision-maker; its children only review or implement, one writer at a time, always in the foreground.

- **Rounds.** At most 3. Each round launches fresh reviewers, in parallel and in the foreground, on the worker's model with read, grep, find and ls only. They read the series (`format-patch` output, which holds the commit messages), the tree after it, the task, the plan and the history. Angles, taken from the change: always correctness and regressions (riscv64, without breaking other architectures), tests and validation (CI coverage included), and simplicity (scope, the plan's path coverage and precedent); security, performance, or the project's conventions and the steering of the history are added when the change touches them. Three strong reviewers are preferred to many.
- **Findings.** Reviewers label findings P0 (blocks publication), P1 (fix now) or P2 (note), and end with a verdict: BLOCK, OK, or OK with notes. After a round the worker fixes what a P0 or a worthwhile P1 asks, through one forked `worker` child, or itself when the child fails. It starts no fix pass after 175 minutes and no round after 210 minutes of the 330 minute run, so that a review round always follows a fix pass.
- **No reviewers.** When the `subagent` tool is missing or a reviewer launch returns an error, the worker does not review the series itself: it delivers the series as usual and records `rounds` 0 and `stopped_because: "reviewers_unavailable"`.
- **Stop.** When fresh reviewers find no P0 and no P1 worth fixing, when only optional notes remain, when the cap is reached, when time runs out, or when a decision that the worker may not take is needed. In the last case the outcome is `needs_clarification` with the question.
- **Closing a P0.** Only the fresh reviewers of a later round close a P0 finding, as fixed or withdrawn. The worker never closes or drops one.

The last round must have reviewed exactly the series that is published, and nothing changes after it. The worker records the loop in `report.json` as `review_loop`: the rounds, the SHA-256 of the series each round reviewed, why it stopped, at most 10 findings with their status and what became of them, and a summary.

## The worker gate

Before any token, the trusted worker gate validates the Result's structural scope, its debug commits, and its reproduction. It has no destination token and no publication path of its own. The [commit rules]({{ '/pipeline/contribution-guidelines/' | relative_url }}#how-the-rules-are-enforced) are part of the gate.

The `changed_files` of the proposal are the net delta from `expected_head` to the series applied, for an append and for a rewrite. The gate, which has only the mbox, requires every path of the series and every claimed file to be in the approved scope, and for an append every claimed file to be a path of the mbox; the trusted publisher then requires the claim to equal `git diff --name-only --no-renames` from `expected_head` to the rebuilt candidate exactly.

A loop that records `reviewers_unavailable`, or that reports more rounds than the agent's log (`agent-stdio.log`, read by the publish job) shows successful launches of the `reviewer` agent, is no review (`review_loop.ReviewersUnavailable`): the gate writes status `unreviewed`, nothing is published and the task is run again with nothing charged (at most 3 free relaunches before each charged retry). The worker's prose is never read for this. For a patch, the gate also checks the review loop (`review_loop.check`). It is the agent's own account, so the gate checks its shape and its P0 findings, not that the reviews happened:

- at least one round ran, and the loop did not stop for a decision;
- no P0 finding is open or deferred;
- a P0 finding is closed only in a later round than the one that raised it;
- the loop names one reviewed series per round, and the last round reviewed exactly the delivered series (the SHA-256 of the proposal's `patch_digest`).

A patch that fails the check is a rejected proposal: nothing is pushed, `reject_patch_proposal` returns the contribution to `development.fix_needed`, and the attempt is charged to `no_progress`. The pending feedback is kept.

## A question for a human

When the next step is a decision that only a human can take (a CI failure the series does not cause and the scope does not allow to fix, unclear scope or maintainer intent), the worker delivers the outcome `needs_clarification` with `operation: "none"`, no patch, and the question in `diagnosis`, with its options and its recommendation. It is not a failure and not a rejected proposal. The worker gate passes it on as its own verdict and asks for no reproduction and no report; trusted code pauses the contribution in `development.waiting_human` (in `upstream_review.waiting_human` for a revision task) with the pending action `answer_question`, charges nothing against the agent's tries, and stores the question, redacted and bounded, as evidence.

The tracking issue gets a short entry: the agent needs a decision before it can continue, the question in full as plain text, its options as a list with one item per option (`(a)`, `(b)`, ...), and the action. The worker's text is escaped so nothing in it renders as Markdown or HTML, mentions are held in code spans, and URLs are replaced by `link`. The human answers in a comment of the tracking issue, then posts `/upstreaming resume revision=N reason="..."`. The resume requests a new task, and its history carries the question and the answer: the comment of an account of the command authority is steering, and the worker reads the newest steering first. Delivering a question when the history already holds its answer is the worker's mistake: it acts on the answer within the scope of the task.

The publish-only retry skips the worker gate, so before it pushes, the trusted publisher's preflight runs `review_loop.check` again on the worker report against `patch_digest`. This run does not use the agent-log launch count. A loop that fails this check is rejected as a validation failure. A loop that records no review is `unreviewed`.

## Reproduction evidence

Every patch, repair, and revision Result carries a reproduction:

- the exact image digest and `riscv64`;
- the exact commands, their exit statuses and log digests;
- the enforced limits.

The trusted worker gate accepts a `patch` or `no_change` outcome only with at least one passing direct `docker run --platform linux/riscv64` command of the exact image reference. The recorded command must contain that reference verbatim; a placeholder such as `<image>` does not count, and the rejection reason says so, so the next attempt can correct it.

`gh act` is an optional aid. A separate pre-agent step installs it best effort, hash-pinned, and records `available` or `unavailable` in `/tmp/gh-aw/agent/gh-act-status`; it never fails the run. Its workflow, job, and runner-mapping evidence (`reproduction.workflows`) is recorded only when the worker used it, and then in full.

- A `gh act` failure (capacity class `act_unsupported`, advisory per `capacity.blocks_outcome`) never blocks an outcome whose direct commands passed.
- A blocked Result in a `reproduction-image-infrastructure` cluster whose only failed commands are `gh act` is refused as a validation failure, with its reason fed back, instead of being counted as an infrastructure blocker.
- Stored proposals and evidence with `workflows` and `runner_mappings` stay valid.

## Publication

A separate trusted publish job publishes the verified proposal. It:

- reconstructs the proposal in a fresh repository;
- enforces scope and workflow safety;
- persists operation evidence;
- pushes under an exact-head lease.

Once the gate accepts a patch, the publish job of the worker's run pushes it. After the push it posts the summary of the review loop as one short comment on the pushed commit, which shows on the development PR (one line, what to do, a bullet for each finding left open, the rest collapsed); the post is made once, with no retry, and a failure is only logged. The publish-only retry of a failed push posts the same summary and finds an earlier one by its marker. After a confirmed push of a task that carried review feedback (reviews, inline comments or conversation comments of the development PR), the same job answers each item and resolves the inline review threads (`python -m review_response`), with a separate one-fork token that carries only `pull-requests: write`. Each reply is the worker's `feedback_responses` text for that item, on one line of at most 300 characters (the worker is told to write one or two short sentences), marked with the item and the pushed head, so a retry does not post it twice; an inline comment's thread is then resolved. This is best effort: an error (a missing response, a thread not found, an API failure) is a warning and a step summary line, never a failed or undone publication, and the actions taken are kept as `feedback-responses.json` in the publication artifact. Nothing is answered for a contribution in upstream review, where a human answers the reviewers, nor for a `no_change` Result, which publishes no commit. A repair worker's report of a failure not caused by the patch is published by rerunning the failed jobs on the exact head, with a one-fork token that carries only `actions: write`.

## Development PR and CI

The first published patch has no development PR yet: the controller opens it once the push is confirmed, and folds the Result of the worker once the PR is recorded. `dev-pr.yml` creates or discovers one marked same-fork pull request from `riscv64-dev` into the fork's branch named like the upstream base, bootstraps inherited Actions safely, and executes the CI reruns the collector records for interrupted CI. The controller observes CI on the exact head: with no job pattern recorded for the project, CI passes when every executed job of the latest attempt of every workflow run on the head passed and at least one job executed, whatever the jobs are named. Skipped, neutral and stale jobs do not count. A job whose name marks it as publishing (`publish`, `upload_pypi`, `upload to pypi`, `validate-release-request`) never counts. A cancelled job, or one that lost its runner, is interrupted: CI does not pass, and the job's run is rerun. CI that is complete and still establishes no verdict waits for a human, and so does a head on which no workflow run exists 2 hours after its development PR showed it: the tracking issue then names the workflows of the fork, the ones the pipeline disabled and why, and the trigger filters that skip the PR's base. The [Transition Engine]({{ '/state-machine/engine/' | relative_url }}#development) lists the rows, and [CI reruns]({{ '/state-machine/engine/' | relative_url }}#ci-reruns) describes how reruns are requested and read back.

## Which workflows of the fork run

Fork provisioning (at the fork's default branch) and every development PR run (at `riscv64-dev`) read each workflow of the fork as data and enable or disable it for the whole fork (`provisioning.configure_inherited_workflows`, the rule in `provisioning.workflow_problem`). The pipeline itself causes `pull_request` events (it opens, closes, reopens and edits development PRs), pushes and creates its own branches, and comments on PRs and commits, so a workflow it enables runs on those events.

- A workflow triggered by `pull_request_target` or `workflow_run` is disabled.
- Every job that writes is checked: any scope at `write` (`id-token: write` and `contents: write` included, also `write-all`), from the job's own `permissions` or else the workflow's. The job must be unable to run on those events: its `if:` is false on them, by a test that the ref is a tag (`startsWith(github.ref, 'refs/tags/')`, `github.ref_type == 'tag'`) or that the event is `workflow_dispatch` or `release`, or a bare test of a boolean `workflow_dispatch` input that is not required and defaults to false (the pipeline never passes an input, and an input is empty on every other event), alone or in a conjunction, and every alternative of a disjunction is such a gate; or the whole workflow can be triggered only by `workflow_dispatch`, `release`, or a `push` of tags or of branches whose filters cannot match a `riscv64` branch. Any other trigger (`schedule` and `issue_comment` too) counts as one the pipeline may cause.
- `workflow_dispatch` is a gate because the pipeline's only dispatch, the handoff's CI dispatch on the clean head, refuses a workflow with a job that writes and that the dispatch would run (only a tag, a release, or such an input gates it there).
- A job's `environment:` is no gate: GitHub creates an environment the fork does not configure, with no protection rule, the first time a job names it.
- Anything else that writes keeps the workflow disabled; a workflow whose jobs do not write is enabled. The tag-gated release jobs of a project (`resvg-py`'s `CI.yaml`) therefore leave its CI enabled, while an ungated OIDC publisher on `pull_request` disables its workflow.

## Infrastructure blockers

Exact Docker-infrastructure blockers are normalized into durable rehearsal evidence and charged to the bounded `no_progress` budget. The fresh task revision that follows is charged to the attempt budget when it is allocated.
