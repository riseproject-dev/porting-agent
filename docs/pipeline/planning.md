---
title: Planning
parent: Pipeline
nav_order: 2
permalink: /pipeline/planning/
---

# Planning
{: .no_toc }

Planning turns a frozen request into a verified plan. The planner is an agentic workflow that researches the project and reports; trusted code validates what it returns and decides what happens next.

<details open markdown="block">
  <summary>Contents</summary>
  {: .text-delta }
1. TOC
{:toc}
</details>

## What the planner researches

The planner researches:

- upstream history and contribution policy;
- build and test topology and release mechanics;
- dependencies and prior architecture work;
- the complete tracking issue and its comments, and issue and pull request history including reviews;
- CI and release topology, maintainers and contribution rules, project reports, and the project graph;
- the riscv64 availability of the project's dependencies in its ecosystem, and for a Python project the public and RISE dependency-wheel evidence;
- the project's [contribution guidelines]({{ '/pipeline/contribution-guidelines/' | relative_url }}).

## The project record

The project may be written in any language and is planned on its own build, test, and release tooling. The plan records it in `project`: its languages, build systems, how it builds and tests, its release channels with whether each already serves riscv64, and the state of its toolchain on linux/riscv64.

## Dependency audit

The audit covers every build and test dependency and every tool the CI downloads, in the project's ecosystem:

- Go modules and `GOARCH`
- Rust targets and `-sys` crates
- C and C++ libraries
- JDK and JNI natives
- JavaScript native addons
- container base images

A Python project is also audited against public PyPI and the RISE index. That a project has no Python package, wheel, or PyPI release is never a reason to park.

## How planning is dispatched

1. The controller selects every queued contribution that is due, up to the 16 tasks in flight the queue admits (`concurrency.coding_workers`, equal to the pool's open-Claim limit), and commits an immutable `active_task` request for each, one per contribution. It commits the task's whole content as a task file (`task` evidence, `.state/evidence/task-<hex>.json`) in the same state commit as the task's history. That is a later tick when the history is deferred.
2. It launches `dispatcher.lock.yml`.
3. Trusted dispatcher preparation stages that exact request into the native queue. The Work does not carry the task: it carries a payload of fixed size made of the task identity, a reference to the committed task file (the control repository, the pinned commit, the path, the SHA-256 and the evidence id), and the resource scope and effect contract. The planner's trusted pre-agent step resolves the task from that file and checks it against the SHA-256 and the Claim's task identity. A task whose history or task file is not committed yet waits for a later dispatcher run. The model never selects or mutates queue Work.
4. Each dispatcher run stages one node for every requested task (at most one per contribution) and admits one Claim, and so launches one planner or worker run, for each of them, up to its dispatch budget of 16 (`dispatch-workflow` with `max: 16`), which is also the pool's `logical_limit` and `native_limit`. Planning dispatches the planner profile through gh-aw native queue Work.

The controller normally builds a requested task's task file in the tick that records it. If it cannot build the file, for example because the upstream identity or base is not bound or the task has no frozen tracking-issue description, it raises a pipeline alert and commits no task file. The dispatcher defers a task whose history or task file is not committed yet. It reports and skips a task whose task file cannot be read at the pinned commit, or whose queue payload is over its bound, so that task never blocks the dispatch of another contribution. The controller's dispatch recovery then decides what happens to it.

## Queue policy

Before it stages any queue Work, the dispatcher compares the compiled queue policy of its lock with the Policy installed in the ledger. When the compiled policy does not preserve the installed one, which gh-aw refuses on every dispatch (a dropped worker profile, or a changed limit, retry, per-account limit or profile authority; only the ref and logical contract of a profile change freely), and the queue is quiescent, the dispatcher publishes the compiled policy as a new Policy epoch through an administrator `policy` request authenticated as its own run.

The compiled policy has the `planner` and `worker` profiles only.

Then, with the same administrator authentication, it cancels the available queue Work that no dispatch may serve (`scripts/work_queue_retire.cjs`), since a dispatch claims the next available Work of the pool whatever its contribution. Work of a contribution that has no record in the committed state it read, enqueued before that state was committed, is cancelled with the reason `contribution_removed`, so a removed contribution's Work never takes a Claim and a run ahead of a requested task again. Work admitted under a worker contract that a later compilation of its workflow replaced (gh-aw's `obsoleteWork`) is cancelled with gh-aw's reason `worker_contract_obsolete`, and the controller allocates a fresh graph for its task. Claimed Work and Work a delivery waits on are never touched, and a failure of the step leaves the queue unchanged without failing the run.

## What the planner reads

Its task carries a history (`context.history`), which a trusted pre-agent step fetches at the pinned commit and checks. See [Reports and History]({{ '/pipeline/history/' | relative_url }}). The planner reads, in order:

1. The owner's steering: edits of the tracking issue description and comments by accounts in the command authority. This is how the owner steers planning.
2. The tracking issue comments, as untrusted research.

The frozen description stays the plan's `tracking_issue_description_digest`. The planner holds no destination credential; see [Credentials]({{ '/security/credentials/' | relative_url }}#agents).

## The plan's decision

The plan's proposal decides one of three outcomes:

| Decision | Meaning |
|:---------|:--------|
| `develop` | A bounded patch, with its admission class and allowed paths. |
| `park` | A task stops. A human can restart it with `/upstreaming refresh`, optionally with an admission override. |
| `close` | Final. Only for a project that needs no riscv64 work. |

A `close` is only for a project released on PyPI whose latest release of every requested distribution already installs on riscv64 from PyPI: a riscv64 wheel, or pure-Python wheels only. PyPI is the one registry a close is confirmed from.

- The trusted gate refuses a close without a PyPI release channel, with a release channel that lacks riscv64, or without a recorded package.
- The controller confirms the close from PyPI itself, requires each PyPI project to name the upstream repository in its metadata, and rejects a close that PyPI does not confirm.
- A project of another ecosystem that already serves riscv64 is parked with that evidence.

The [Transition Engine]({{ '/state-machine/engine/' | relative_url }}#the-plan-decides) lists the row each case takes.

## Plan schema versions

| Version | What it records |
|:--------|:----------------|
| 1 | No contribution guidelines. |
| 2 | Contribution guidelines, but no `project`. |
| 3 | The project, but no series requirements. |
| 4 | Series requirements. Required for every new plan. |

Plans stored under an older version stay readable. Version 4 also allows two optional objects, `highlights` and `ci`, that only shape the plan comment; a plan without them is as valid as one with them, so the version did not change.

## Validation and publication of a plan

- One `porting-out` artifact holds a schema-valid plan and proposal, bound to the task, contribution, revision, tracking-body digest, and complete path coverage.
- Trusted pre-safe-output validation runs before native Completion.
- A separate trusted record job resolves the exact Claim's verified Result from the gh-aw ledger, downloads only its authorized artifact, and revalidates it. It then publishes a bounded App-authored plan comment, or edits the contribution's existing one in place, and returns a `porting-publication` artifact for deterministic reconciliation.

## The plan comment

The comment on the tracking issue is short: bullets, a table, and the CI the plan records, with the explanation folded into `<details>` blocks so the issue stays the one place that says why.

- It opens with the plan's `highlights` (an optional list of three to six one-sentence bullets), or, for a plan without them, the first sentences of the summary.
- "Proposed direction" holds the decision, the admission class, the scope, the reason, and the next steps. Everything else the proposal records (build and dependency notes, fork guards, release coverage, the path coverage) is in the folded "Full summary and proposal".
- "CI" is shown only when the plan records it (the optional `ci` object): per workflow, whether it is, or looks like, a stock generated one (`maturin generate-ci`, a cibuildwheel template), the actions with their versions and pinned hashes, how the language toolchain is set up (for example `actions/setup-python` or `astral-sh/setup-uv`), the runner labels with the custom ones marked, and the matrix excerpt and the proposed change as fenced code. A stock generated workflow that needs a matrix change of one to four lines is one line.
- "Dependency and ecosystem evidence" is a short table: the dependency graph, the ecosystem report, and the release channels with their riscv64 state. "Documentation" and "Maintainer reviews" are a few bullets each.
- "Research coverage", "Relevant prior work" (riscv64 history only: an arm64-only item is left out), and the verified Result identity are folded.

Every link is a Markdown link with a short text (`comment_links.linkify`), such as `[o/r#45](...)` or `[CONTRIBUTING.md](...)`, never a bare URL. The comment keeps the hidden marker of the exact Result, so a retry finds it instead of posting again.

There is one plan comment per contribution. It carries a second hidden marker, `<!-- upstreaming-plan:<contribution_id> -->`, and every later plan of the contribution (a refresh, an automatic refresh, or any later planning task) edits that comment in place instead of posting a new one. An edit puts one line at the top, `Plan updated on <date> after a re-plan.`, and the Result marker is replaced, so the comment always says which Result it shows. The publisher lists the comments of the issue once (at most ten pages of 100; more fails visibly), picks the newest comment authored by the control App that carries the plan marker (or, on an issue from before the plan marker, a Result marker), and edits it with the rest of its body replaced; it posts only when there is none. A comment by anyone else is never edited, even with the marker, and older plan comments of an issue are left as they are. The comment also carries a hidden `<!-- upstreaming-plan-revision:<n> -->` marker (a comment without it counts as revision -1), and a plan is never written over a comment that shows a higher revision: that is a no-op with a log line, and the receipt says `stale`. Running the same Result again changes nothing, the update line included. The publisher fails when the App author is not given; the workflow token is never a fallback.

## When planning fails

A failed or interrupted planning run fails closed and is recovered by the controller. See [Recovery and Retries]({{ '/operations/recovery/' | relative_url }}).
