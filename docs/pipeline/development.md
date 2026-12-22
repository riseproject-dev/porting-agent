---
title: Development
parent: Pipeline
nav_order: 4
permalink: /pipeline/development/
---

# Development
{: .no_toc }

Development turns a verified plan into a patch that passes CI on the fork. The worker model writes and commits the patch; trusted workflows push, check, and observe, on the fork the controller created before planning.

<details open markdown="block">
  <summary>Contents</summary>
  {: .text-delta }
1. TOC
{:toc}
</details>

## Fork provisioning

Development starts on a fork and a development branch that already exist. The controller creates them itself for every accepted request, in `queued.provisioning`, before the request is planned; no agent and no other workflow takes part, and a verified plan that decides to develop goes straight to the first patch task (`development.fix_needed`). A request whose plan later parks or closes it has a fork all the same.

The reconcile step of `controller.yml` provisions one request per run in its Python code, with two separate tokens of the forks' organization App that it mints itself:

1. A creation-only token, minted only when the fork is absent.
2. A token for the one fork, with Administration, Actions, Contents, and Workflows write.

It creates the fork in `riseproject-upstreaming`, named `<owner>--<repo>` after the upstream (`riseproject-upstreaming/Chia-Network--chia_rs` for `Chia-Network/chia_rs`, `provisioning.default_fork_name`), with the upstream tags, sets its Actions settings and inherited workflows, waits in its run, for at most 15 minutes, until a fork it created answers with its git data, puts `riscv64-dev` at the bound base commit, and verifies the fork's parent, the repository ids, the settings, the workflow registration, and that branch; the controller reads the fork and the branch back before it records them. A matching fork is reused, also one created under the earlier name, the upstream's repository name alone (`riseproject-upstreaming/chia_rs`, `provisioning.legacy_fork_name`): a request that names no fork yet reads the default name first and then that one, and a fork keeps the name its record holds. A name that would be longer than the 100 characters GitHub allows is the earlier one. A `riscv64-dev` that an earlier generation or an earlier request left at another head is moved to the bound base commit, and the event names the head it had; the branch of a request that returned by a refresh, whose record names its fork, is kept as it is, and so is a branch another contribution develops on. A repository at the fork's name that is not a fork of the upstream, including a fork of another repository of the upstream's fork network (GitHub allows one fork per network in the organization), is never reused: provisioning stops and the tracking issue explains the clash to a human.

A definite failure sends the request to a human at once (`queued.waiting_human` with `provisioning_failed`). A temporary one is tried again by a later controller run, up to `retries.github_failures` (3) failures in a row (`github_failures`), then waits for a human with `provisioning_exhausted`. A token that could not be minted fails the controller run itself: each token is minted once, and the next run tries again. `/upstreaming resume` provisions again once the cause is corrected; `/upstreaming park` stops. The worker run does not create anything: its step before the agent fails when the task names no fork or the fork has no `riscv64-dev`. The rules are in the [Transition Engine]({{ '/state-machine/engine/' | relative_url }}#fork-provisioning).

## The worker

`worker.md` runs once per task, launched by the controller with a plain `workflow_dispatch`, and runs uncredentialed. A trusted pre-agent step resolves its task from the dispatch inputs with `python3 -m scripts.task_file resolve`. It uses:

- a normalized generated lock;
- pinned QEMU and an optional pinned `gh-act`;
- `rg` (ripgrep 14.1.1) and `fd` (10.2.0), upstream static release binaries checked against pinned SHA-256 values, which the `grep` and `find` tools of the agent and its reviewers run (Pi does not download them offline);
- a read back of the immutable plan;
- the history of the contribution and the files it lists (every plan, the report and the patch of every earlier attempt, the logs of the failing CI jobs), fetched and checked by the same pre-agent step: the worker must read them and must not deliver again an approach they record as failed, rejected or abandoned unless it has new evidence (see [Reports and History]({{ '/pipeline/history/' | relative_url }}));
- a direct build and test reproduction contract using the [reproduction image]({{ '/operations/reproduction-image/' | relative_url }}), run with the agent's `docker` on the [isolated build daemon]({{ '/security/agents/' | relative_url }}#the-build-daemon), which shares only `./fork` (the worker mounts it with `--user 0:0`, so the build writes the checkout as the agent);
- the review loop of its patch;
- bounded proposal evidence.

The worker holds no destination credential and cannot push: a separate job of its run pushes its commits (see [The push](#the-push)). See [Agent Isolation]({{ '/security/agents/' | relative_url }}).

## The review loop

The worker reviews its own patch before it delivers it, in the same run, with a review loop that its prompt describes and that runs on the `subagent` tool of `pi-subagents`. Development, review and fixes are one workflow; there is no separate review task and no unpushed patch.

Once the series is committed and validated in the image, the worker runs the loop its prompt describes. The worker is the controller and the only decision-maker; its children only review or implement, one writer at a time, always in the foreground.

- **Rounds.** At most 3. Each round launches fresh reviewers, in parallel and in the foreground, on the worker's model with read, grep, find and ls only. They read the series (`format-patch` output, which holds the commit messages), the tree after it, the task, the plan and the history. Angles, taken from the change: always correctness and regressions (riscv64, without breaking other architectures), tests and validation (CI coverage included), and simplicity (scope, the plan's path coverage and precedent); security, performance, or the project's conventions and the owner's items of the history are added when the change touches them. Three strong reviewers are preferred to many.
- **Findings.** Reviewers label findings P0 (blocks acceptance), P1 (fix now) or P2 (note), and end with a verdict: BLOCK, OK, or OK with notes. After a round the worker fixes what a P0 or a worthwhile P1 asks, through one forked `worker` child, or itself when the child fails. It starts no fix pass after 175 minutes and no round after 210 minutes of the 330 minute run, so that a review round always follows a fix pass.
- **No reviewers.** When the `subagent` tool is missing or a reviewer launch returns an error, the worker does not review the series itself: it delivers the series as usual and records `rounds` 0 and `stopped_because: "reviewers_unavailable"`.
- **Stop.** When fresh reviewers find no P0 and no P1 worth fixing, when only optional notes remain, when the cap is reached, when time runs out, or when a decision that the worker may not take is needed. In the last case the outcome is `needs_clarification` with the question.
- **Closing a P0.** Only the fresh reviewers of a later round close a P0 finding, as fixed or withdrawn. The worker never closes or drops one.

The last round must have reviewed exactly the series that is delivered and pushed, and nothing changes after it. The worker records the loop in `report.json` as `review_loop`: the rounds, the SHA-256 of the series each round reviewed, why it stopped, at most 10 findings with their status and what became of them, and a summary.

## The worker gate

The trusted worker gate validates the Result's structural scope, its debug commits, its reproduction, the series requirements of the plan and the attribution trailers of its commits. It holds no token. For a patch it runs after the push, on the pushed commits (`fork_push check`, see [The push](#the-push)); for an outcome that pushes nothing (`no_change`, `blocked`, `needs_clarification`) it runs in the same job without a push. The [commit rules]({{ '/pipeline/contribution-guidelines/' | relative_url }}#how-the-rules-are-enforced) are part of the gate.

The `changed_files` of the proposal are the net delta from `expected_head` to the pushed head, for an append and for a rewrite. The gate, which reads the mbox, requires every path of the series and every claimed file to be in the approved scope, and for an append every claimed file to be a path of the mbox; the check after the push then requires the claim to equal `git diff --name-only --no-renames` from `expected_head` to the pushed head exactly, and the commits the mbox names to be exactly the pushed ones.

A loop that records `reviewers_unavailable`, or that reports more rounds than the agent's log (`agent-stdio.log`, read by the push job) shows successful launches of the `reviewer` agent, is no review (`review_loop.ReviewersUnavailable`). For a patch the series is already on the branch, so this is a failed check of the pushed head: `reject_pushed_patch` returns the contribution to repair and charges `failed_tasks`. The worker's prose is never read for this. For a patch, the gate also checks the review loop (`review_loop.check`). It is the agent's own account, so the gate checks its shape and its P0 findings, not that the reviews happened:

- at least one round ran, and the loop did not stop for a decision;
- no P0 finding is open or deferred;
- a P0 finding is closed only in a later round than the one that raised it;
- the loop names one reviewed series per round, and the last round reviewed exactly the delivered series (the SHA-256 of the proposal's `patch_digest`).

A patch that fails the check stays on the branch, but the controller does not accept it: `reject_pushed_patch` records the pushed head, returns the contribution to `development.fix_needed`, and counts the task in `failed_tasks`. The pending feedback is kept, and the report is kept for the repair, which starts from the pushed head, with the stage and reason of the failed check, which the history of the repair carries; a report that is missing or invalid never keeps the head from being recorded. The controller reads the branch itself for every Result that says it pushed, that its push failed, or that the branch moved: a push that landed is recorded whatever the push job reported.

## A question for a human

When the next step is a decision that only a human can take (a CI failure the series does not cause and the scope does not allow to fix, unclear scope or maintainer intent), the worker delivers the outcome `needs_clarification` with `operation: "none"`, no patch, and the question in `diagnosis`, with its options and its recommendation. It is not a failure and not a rejected proposal. The worker gate passes it on as its own verdict and asks for no reproduction and no report; trusted code pauses the contribution in `development.waiting_human` (in `upstream_review.waiting_human` for a revision task) with the pending action `answer_question`, charges nothing against the agent's tries, and stores the question, redacted and bounded, as evidence.

The tracking issue gets a short entry: the agent needs a decision before it can continue, the action, then the question in full as a quoted block of readable Markdown (its paragraphs, lists, emphasis and fenced code blocks kept as the worker wrote them, each line behind `> `), its options as a numbered list with one item per option (the worker numbers them `1.`, `2.`, ...; in a question recorded when workers lettered them, `(a)` is 1, `(b)` is 2), and the recommendation, each its own paragraph and none a bullet, so that a quote reply keeps them whole. The options start at an `Options:` label when the question has one, so an option the question itself names ("after option (a)") stays in the question; with no label they start at the first `(a)`. A `Recommendation:` label after the options ends them, and in a lettered question the options the recommendation names by letter are named by their number. The worker names each CI run by its GitHub URL, shown as a link `run <id>`; a run it names by its number alone (`run 49834425620`) is linked to that run on the fork, where the worker's CI runs. The worker's code spans, emphasis and GitHub links render as written, while nothing in it notifies or is HTML: mentions and issue references are held in code spans linked to their GitHub page, an image shows as text, `<` and `>` are escaped, a bare GitHub URL becomes a Markdown link with a short text, and any other URL is replaced by `link`. The human answers in a comment of the tracking issue, then posts `/upstreaming resume revision=N [reason="..."]`. When the answer lets the agent change files outside the scope of the task, or rewrite the history of the upstream PR, the resume names them: `/upstreaming resume revision=N paths=FILE,FILE operations=rewrite [reason="..."]`, with exact paths and `operations=rewrite` only where a rewrite is allowed. The comment alone never widens the scope: only these fields of the command do, and they apply to every write task that follows until another resume names them again or a new generation starts (see [Stop and resume]({{ '/state-machine/engine/' | relative_url }}#stop-and-resume)). The resume requests a new task, and its history carries the question and the answer: the comment of an account of the command authority is one of the owner's items of its `conversation`, and the worker reads the newest of them first. Delivering a question when the history already holds its answer is the worker's mistake: it acts on the answer within the scope of the task.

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

## The push

Every commit on `riscv64-dev` is signed by GitHub, so a project whose CI requires signed commits (such as one that runs `git verify-commit` on every commit of a pull request) accepts the development PR as it accepts the upstream one. A signed commit has the tree and message of the commit the worker made, and its own SHA.

The worker commits its patch in its checkout of the fork and delivers the commits as a git bundle (`series.bundle`), the same series as `patches.mbox` for its reviewers, a proposal whose `head` names the last commit and whose `reconstruction_base` names the start of the series (`expected_head` for an append, `base_sha` for a rewrite), and its report. The worker prompt states both; a `reconstruction_base` other than that start is rejected before the push, and the rejection names the expected commit. The `push` job of the same worker run, on a fresh runner after the agent job ended:

- verifies the Result of the run and, without any token, checks the proposal against the trusted task and record, pushes nothing while the policy is `read_only`, runs the final check against the branch head read now, confirms the fork's identity, and unbundles the commits into a fresh bare repository (the head must descend from the start of the series and from the approved base);
- mints a token for exactly that fork with `contents: write`, and `workflows: write` only when a commit touches `.github/workflows/`;
- creates each commit again through the Git Data API of the fork with that token, with the tree and message the worker committed and no author or committer, so GitHub signs it under the App's identity; each signed commit is rebuilt locally from the payload and signature GitHub returns and must hash to the SHA GitHub gave it;
- pushes the signed head with a lease on the head the task started from (`--force-with-lease`), and reads the branch back; a branch that already holds a signed image of the delivered commits is a push that landed and is not signed or pushed again;
- runs the remaining checks on the delivered commits, which hold exactly what the signed ones hold, without a token: the [worker gate](#the-worker-gate), the commits of the mbox against the pushed ones, the claimed files against the pushed delta, and the admitted scope and workflow safety (`publisher.validate_update`).

A failed check does not undo the push. The outcome names the signed head (`head`) and the delivered one (`series_head`). The controller reads the branch head itself and accepts a pushed patch (`record_pushed_patch`) only when the branch is at the head the Result names and the checks passed; a failed check returns the contribution to repair from the pushed head (`reject_pushed_patch`), a push that did not land is a task without a usable Result that the controller requests again, and a branch that moved is replanned (`discard_stale_patch`). Nothing else is recorded for the push: the branch head is its proof. The [Transition Engine]({{ '/state-machine/engine/' | relative_url }}#what-the-worker-run-pushes) describes the outcomes.

After the push the job posts the summary of the review loop as one short comment on the pushed commit, which shows on the development PR (one line, what to do, a bullet for each finding left open, the rest collapsed); the post is made once, with no retry, and a failure is only logged. After a push whose checks passed, of a task that carried review feedback (reviews, inline comments or conversation comments of the development PR), the same job answers each item and resolves the inline review threads (`python -m scripts.review_response`), with a separate one-fork token that carries only `pull-requests: write`. Each reply is the worker's `feedback_responses` text for that item, on one line and whole, never cut, with every issue and pull request named in full (a `#N` in the upstream) (the worker is told the reply is posted as it writes it, and to write one or two short sentences), marked with the item and the pushed head, so it is not posted twice; an inline comment's thread is then resolved. This is best effort: an error (a missing response, a thread not found, an API failure) is a warning and a step summary line, never a failed or undone push, and the actions taken are kept as `feedback-responses.json` in the `porting-publication` artifact. Nothing is answered for a contribution in upstream review, where a human answers the reviewers.

Every comment on the development PR is review feedback, a question included: trusted code does not sort the comments by their words, and the worker of the task that carries them judges what each one asks. A change is made in the patch. When every item asks a question, the worker answers each one in its `feedback_responses` and changes nothing (`no_change` with `operation: none`, no reproduction needed); the worker gate passes it on as `answered`, the same step and token post each answer under its comment, marked with the item and the unchanged head, and leave the thread open. The controller folds it as `answer_feedback`: the feedback is no longer pending, nothing is charged, and CI on the unchanged head is observed again, so a head whose tests passed returns to the submission gate. Any other `no_change` Result pushes no commit and answers nothing. A repair worker's report of a failure not caused by the patch is carried out by rerunning the failed jobs on the exact head, with a one-fork token that carries only `actions: write`.

What a prompt-injected worker can push with this design, and why it is accepted, is on [Agent Isolation]({{ '/security/agents/' | relative_url }}#the-push-of-a-worker-run).

## Workflow changes

The worker prompt shapes the changes a worker makes to the project's workflow files:

- a version upgrade that riscv64 needs (an action, `cibuildwheel`, an image, a tool) is a commit of its own before the riscv64 commit, with the reason in its message, and the riscv64 commit adds only riscv64. The worker splits them while it develops, since the submission rewrite cannot split a commit;
- a job on `ubuntu-24.04-riscv` installs CPython with `actions/setup-python` (`v7.1.0` or later), whose `mirror` input points at the riscv64 builds of `riseproject-dev/python-versions` for the riscv64 jobs only. The default source, `actions/python-versions`, has no riscv64 builds.

## Development PR and CI

The first pushed patch has no development PR yet: the controller opens it for the head it reads on the branch, and folds the Result of the worker once the PR is recorded, whether the checks made after the push accepted the head or rejected it. It makes the call itself, in its own run, with a token of the forks' organization App that it mints for the one fork: it looks for an open same-fork pull request from `riscv64-dev` into the fork's branch named like the upstream base that carries the marker of the contribution and adopts it, or creates one, configures the inherited workflows safely, and reads the pull request back. The pull request is recorded (`open_development_pr`) only on that read-back; a failed call records nothing, and the next controller run reads again, so a pull request is never created twice. After `retries.github_failures` (3) passes in a row with a failed call (`github_failures`) the contribution waits for a human. The controller also requests the reruns that the observation records for interrupted CI, and reads the new attempts back. The controller observes CI on the exact head through the latest checks shown on the pull request web UI: it keeps only checks from Actions runs triggered by `pull_request` and associated with a pull request, and ignores push, dispatch, superseded and hidden runs. With no job pattern recorded for the project, CI passes when every selected check passed and at least one job executed, whatever the checks are named. Skipped, neutral and stale jobs do not count. A job whose name marks it as publishing (`publish`, `upload_pypi`, `upload to pypi`, `validate-release-request`) never counts. A job that lost its runner is interrupted: CI does not pass, and the job's run is rerun, within the `retries.test_reruns` (2) reruns of one head (`test_reruns`), which the reruns a repair worker asks for share. A cancelled job is a failure for the repair worker (see [Cancelled jobs](#cancelled-jobs)), unless the fail-fast strategy of its matrix or a concurrency group cancelled it: that job does not count, like a skipped one. CI that is complete and still establishes no verdict waits for a human. GitHub does not always start a visible run for a push, so for a head on which no visible workflow run exists 20 minutes after its development PR showed it the controller closes and reopens the PR once to start CI, and a head still without a visible run 2 hours later waits for a human: the tracking issue then names the workflows of the fork, the ones the pipeline disabled and why, and the trigger filters that skip the PR's base. The [Transition Engine]({{ '/state-machine/engine/' | relative_url }}#development) lists the rows, and [CI reruns]({{ '/state-machine/engine/' | relative_url }}#ci-reruns) describes how reruns are requested and read back.

## Cancelled jobs

GitHub cancels a job for reasons that are not a test result. The controller reads the annotations of each cancelled job and records why in the CI evidence: the fail-fast strategy of its matrix after a sibling failed, a newer run of its concurrency group, a runner GitHub does not offer, no runner that took it, or a cause it does not know. The first two do not count: the job is ignored like a skipped one, and the failure that set off the fail-fast is the one the repair names.

A job that asks for a runner label no runner of the fork has (a larger runner that only the upstream organization defines, such as `windows-2022-8-core`, or a self-hosted label of the upstream project, such as `[Linux, ARM64]`: the only self-hosted runners of a fork are riscv64) would stay queued for 24 hours on every head. Once it has been queued for an hour, the controller reads it as cancelled because GitHub does not offer its runner.

Any other cancelled job on the development head is a failure for the repair worker. When no job failed on its own, the contribution returns to `development.fix_needed` (`record_ci_cancelled`) and a repair task is requested; a real failure in the same run takes precedence, as `record_ci_failure`. The history of the repair lists the cancelled jobs of each CI run, with the cause of each cancel and the runner labels the job asked for; there is no log to read for a job that never ran. The worker then:

- disables on the fork, in a `{debug}` commit, the jobs that got no runner or ask for a runner GitHub does not offer. For hosted `macos-*` runners, which GitHub often has none of free for the fork, it removes their matrix entries, or gives a job outside a matrix `if: false`. The workflow file may be outside the plan's allowed paths: a `.github/workflows/*` file that only `{debug}` commits change is admitted on the development branch and never joins the scope. `{debug}` commits never go upstream;
- fixes a cancel its series causes;
- or reports a failure not caused by the patch, which reruns the jobs within `test_reruns`.

The same holds while a contribution waits for the submission command (`handoff.awaiting_submission`), where CI can start again on the head. Only a job that lost its runner is rerun by the controller without a task. Once the submission is prepared, a cancelled job is rerun and then waits for a human: CI there runs on the series without its `{debug}` commits, which a repair cannot change.

## Jobs that already fail upstream or never run there

With no job pattern recorded, every executed job on the development head must pass, including jobs of the project's own CI that the series never touches. A job that already fails upstream is handled like a job that got no runner. Typical causes are a Python version the hosted runner no longer offers, a lint that a newer toolchain made stricter, or a retired action. The repair worker reads the newest completed run of that workflow in the upstream repository against the base branch. If a job of the same name fails there at the same step with the same error, and nothing the series changes reaches that step, the worker disables that job on the fork in a `{debug}` commit. The commit message names each job and the upstream run it fails in. Like any `{debug}` commit, it never goes upstream, and a workflow file that only `{debug}` commits change is admitted outside the plan's allowed paths. A job upstream never runs against its base branch is handled the same way. Its `if:`, or its workflow's, holds on a fork and never in the upstream repository (`github.event.pull_request.head.repo.fork == true`, `github.repository != '<upstream>'`), so it runs on the development PR only because the fork is a GitHub fork. The worker reads the newest completed runs of that workflow in the upstream repository against the base branch, and when the job is skipped, or waits for approval, in each of them and executed in none, it gives the job `if: false` in a `{debug}` commit that names the job, the condition and an upstream run.

A job the series adds or changes, and a riscv64 job, is never disabled this way. A job that passes upstream, or that has no such upstream run, and that upstream runs against its base branch, is repaired or reported as a failure not caused by the patch.

## When the repairs run out

Repairs are bounded by two counters. `failed_tasks` counts the tasks in a row that did not end in a head whose tests pass: a rejected proposal, a pushed patch (its tests are not known to pass yet), a rerun the worker asked for, a run without a usable Result. Passing tests on a head start it again, and so does an actionable review recorded while CI is awaited and no failure is recorded for the head (a review round is not a failed test). So a pushed patch whose tests fail leaves the count as it is and the repair that follows adds to it. `task_total` counts every task of the generation. When `failed_tasks` reaches `retries.failed_tasks` (3) or `task_total` reaches `retries.max_tasks_per_contribution` (36), the contribution waits for a human in `development.waiting_human` (`exhaust_failed_tasks`, `exhaust_task_total`), and the tracking issue names what to do. The pipeline never makes a new plan on its own:

- a comment on the tracking issue, then `/upstreaming resume`, starts the counter that ran out again and requests a task that carries the comment in its history;
- `/upstreaming refresh` runs complete planning again on the existing fork, and its planner receives the whole history: every plan, the report and the patch of every attempt, the logs of the failing CI jobs, and every comment of the owner;
- `/upstreaming park` stops.

See [Recovery and Retries]({{ '/operations/recovery/' | relative_url }}#the-four-retry-counters).

## Which workflows of the fork run

Fork provisioning (at the fork's default branch), the opening of a development PR and a start of CI on it (at `riscv64-dev`) read each workflow of the fork as data and enable or disable it for the whole fork (`provisioning.configure_inherited_workflows`, the rule in `provisioning.workflow_problem`). The pipeline itself causes `pull_request` events (it opens, closes, reopens and edits development PRs), pushes and creates its own branches, and comments on PRs and commits, so a workflow it enables runs on those events.

- A workflow triggered by `pull_request_target` or `workflow_run` is disabled.
- Every job that writes is checked: any scope at `write` (`contents: write` included, also `write-all`), from the job's own `permissions` or else the workflow's, except `id-token: write` (`provisioning.UNTRUSTED_SCOPES`): `riseproject-upstreaming` has no secrets and no configured external OIDC trust, so no relying party accepts an OIDC token of a fork, and an OIDC publisher fails out of the box. The job must be unable to run on those events: its `if:` is false on them, by a test that the ref is a tag (`startsWith(github.ref, 'refs/tags/')`, `github.ref_type == 'tag'`) or that the event is `workflow_dispatch` or `release`, or a bare test of a boolean `workflow_dispatch` input that is not required and defaults to false (the pipeline never passes an input, and an input is empty on every other event), or `github.event_name != 'pull_request'` when `pull_request` is the only trigger of the workflow that those events can fire (`provisioning.pipeline_events`; a `push` limited to tags beside it is not one), alone or in a conjunction, and every alternative of a disjunction is such a gate; or the whole workflow can be triggered only by `workflow_dispatch`, `release`, or a `push` of tags or of branches whose filters cannot match a `riscv64` branch. Any other trigger (`schedule` and `issue_comment` too) counts as one the pipeline may cause.
- `workflow_dispatch` is a gate because the pipeline's only dispatch, the handoff's CI dispatch on the clean head, refuses a workflow with a job that writes and that the dispatch would run (only a tag, a release, or such an input gates it there).
- A job's `environment:` is no gate: GitHub creates an environment the fork does not configure, with no protection rule, the first time a job names it.
- Anything else that writes keeps the workflow disabled; a workflow whose jobs do not write is enabled. The tag-gated release jobs of a project (`resvg-py`'s `CI.yaml`) and an OIDC publisher that runs on every event (`ahocorasick_rs`'s `main.yml`) therefore leave their CI enabled, while an ungated job that writes `contents` on `pull_request` disables its workflow.
- A disabled workflow that a later commit of the series makes safe is enabled in the next pass of the controller, and the development PR is reopened so that it runs on the head (see [the engine]({{ '/state-machine/engine/' | relative_url }})).

## Infrastructure blockers

Exact Docker-infrastructure blockers are normalized into durable rehearsal evidence and counted in `failed_tasks`. The fresh task revision that follows is counted in `task_total` when it is allocated.
