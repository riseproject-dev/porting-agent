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

## How planning is launched

1. The controller selects every contribution in `planning.idle` that is due (a request reaches it once the controller created its fork and development branch, see [Development]({{ '/pipeline/development/' | relative_url }}#fork-provisioning)), up to `concurrency.coding_workers` (16) tasks in flight, and commits an immutable `active_task` request for each, one per contribution. It commits the task's whole content as a task file (`task` evidence, `.state/evidence/task-<hex>.json`) in the same state commit as the task's history. That is a later tick when the history is deferred.
2. A requested task is launched only when its history and task file are committed. The tick that finds them on `origin/main` launches one `planner.lock.yml` run for the task with a plain `workflow_dispatch`, and records the launch as `active_task.launched_at` (`task_launched`) in its state commit. The inputs are `contribution_id`, `task_id` (the task's `active_task.dedupe_key`), `revision`, and `task_file`, the evidence id of the task file. The run takes `task_id` as its name, so the controller finds the run of a task in the listing of runs. The dispatch answers with the id of the run it created, which the controller records as `run_id` of its task file (`.state/evidence/task-<hex>.json`) in the same state commit; the status page links the run from the event that started the task.
3. At most `concurrency.coding_workers` planner and worker runs are in flight, counted from the runs listed as not completed and the launched tasks whose run is not listed yet. A task over the cap waits (`task_launch_deferred` in the report) and a later tick launches it, oldest request first. Without the listing of runs nothing is launched. A task id that already has a run is never launched again.
4. The planner's trusted pre-agent step resolves the task with `python3 -m scripts.task_file resolve`: it reads the task file at the commit the run runs and checks its kind, its evidence id, and its contribution id, task id and revision against the inputs. The model never selects or launches a task.

Before it allocates a task, the controller checks that it can build the task file. When it cannot, for example because the upstream identity or base is not bound or the task has no frozen tracking-issue description, nothing is allocated or charged: the task is held with a pipeline alert until the pipeline code or what the task is built from changes. A launched task whose run never shows, or whose run ends without a usable Result, is recovered by the controller; see [Recovery and Retries]({{ '/operations/recovery/' | relative_url }}).

## What the planner reads

Its task carries a history (`context.history`), which a trusted pre-agent step fetches at the pinned commit and checks, with the files it lists: every earlier plan, the report and the patch of every earlier attempt, and the newest logs of failing CI jobs. The history covers every generation, so the plan of a `/upstreaming refresh` starts from everything known before the refresh. The planner must read it completely, account for the earlier plans and attempts, and not plan again an approach the history records as failed, rejected or abandoned unless it has new evidence, which it names in its research. See [Reports and History]({{ '/pipeline/history/' | relative_url }}). The planner reads, in order:

1. The owner's items of the history's `conversation`: every version of the tracking issue description and of the comments of accounts in the command authority (`authority` true), newest first. This is how the owner steers planning.
2. Every other item of the conversation, as untrusted research, weighed by its trust level and role.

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

Plans stored under an older version stay readable. Version 4 also records the short lines the plan comment shows: `highlights`, `proposal.why` (one to four reasons of the decision) and the `highlights` of a research category (one to three key findings), each one line of at most 240 characters (160 for `highlights`), and the optional `ci` object. The schema allows them on every plan, so a stored plan without them stays valid; `plan_gate` requires `highlights`, `proposal.why`, and the `highlights` of `documentation` and `maintainer_reviews` of every new plan.

## Validation and publication of a plan

- The planner finishes by uploading one `porting-out` artifact with `upload_artifact`, or by staging `report_incomplete` and uploading nothing. The artifact holds a schema-valid plan and proposal, bound to the task, contribution, revision, tracking-body digest, and complete path coverage.
- Before the plan is uploaded, the pre-steps of the `safe_outputs` job check out the control repository, resolve the task of the run ("Resolve the task of the run for the completeness gate", a step of the pipeline), and run `plan_gate` on the staged plan ("Require complete research before the plan is uploaded"). Nothing staged means no plan is uploaded.
- A separate trusted `record` job runs only when `safe_outputs` succeeded and reported exactly one upload. It resolves the run's Result with `python -m scripts.run_result`, which requires exactly one unexpired artifact named exactly `porting-out` of this run at attempt 1, downloads it by id, verifies its SHA-256 digest from the Actions API, and resolves the task again from the inputs. It then revalidates the plan with `plan_gate`. It then publishes a bounded App-authored plan comment, or edits the contribution's existing one in place, and returns a `porting-publication` artifact for deterministic reconciliation.

## The plan comment

The comment on the tracking issue is short: bullets, a table, and the CI the plan records, with the explanation folded into `<details>` blocks so the issue stays the one place that says why. It is short because the planner writes it short, not because the comment cuts text: every text is shown whole. The planner prompt tells the model where each field appears in the comment and how to write it there: the short lines are one line of inline Markdown each, and the longer texts in the folded sections are Markdown prose whose lists are real Markdown lists. A longer text keeps its paragraphs and lists, indented so they stay in their bullet.

- It opens with the plan's `highlights` (three to six one-sentence bullets), or, for a plan from before them, the first whole sentences of the summary.
- "Proposed direction" holds the decision, the admission class, the scope (every allowed path), the reasons (each line of `proposal.why` its own bullet; for a plan from before them, the first whole sentence of the rationale), and the next steps. Everything else the proposal records (build and dependency notes, fork guards, release coverage, the path coverage) is in the folded "Full summary and proposal".
- "CI" is shown only when the plan records it (the optional `ci` object): per workflow, whether it is, or looks like, a stock generated one (`maturin generate-ci`, a cibuildwheel template), the actions with their versions and pinned hashes, how the language toolchain is set up (for example `actions/setup-python` or `astral-sh/setup-uv`), the runner labels with the custom ones marked, and the matrix excerpt and the proposed change as fenced code. A stock generated workflow that needs a matrix change of one to four lines is one line.
- "Dependency and ecosystem evidence" is a short table: the dependency graph, the ecosystem report, and the release channels with their riscv64 state. Each cell is the whole first sentence of the text it summarizes. "Documentation" and "Maintainer reviews" are the `highlights` of those research categories, one bullet each (for a plan from before them, the first whole sentences of the findings); "Maintainer reviews" ends with the people the plan names.
- "Research coverage", "Relevant prior work" (riscv64 history only: an arm64-only item is left out), and the verified Result identity are folded.

Every link is a Markdown link with a short text (`comment_links.linkify`), such as `[o/r#45](...)` or `[CONTRIBUTING.md](...)`, never a bare URL. The comment names people without notifying them: every bare GitHub mention, such as `@user` or `@org/team`, is put in a code span (`comment_links.quiet_mentions`), outside fenced blocks, code spans and HTML comments, and in the text of a link. The planner is also told to write every handle that way. Every GitHub reference is then a code span linked to its page (`comment_links.link_references`): a code span that holds exactly `owner/repo#N`, `owner/repo@sha`, `#N` or `@login`, and a bare `owner/repo#N` or `#N`, with `#N` in the upstream repository and named in full; the planner is told to write the full `owner/repo#N` for a reference anywhere else. For example `` `google/brotli#1636` `` becomes ``[`google/brotli#1636`](https://github.com/google/brotli/issues/1636)``, which GitHub opens as the pull request, and `#1637` becomes ``[`google/brotli#1637`](https://github.com/google/brotli/issues/1637)``: a reader can click it, while the code span still renders no reference that notifies or links on its own. A comment over 60,000 bytes loses whole folded sections, the largest first, each replaced by a line naming the plan record (`.state/evidence/plan-<id>-r<revision>.json`) that holds it; no text is cut. The comment keeps the hidden marker of the exact Result, so a retry finds it instead of posting again.

There is one plan comment per contribution. It carries a second hidden marker, `<!-- upstreaming-plan:<contribution_id> -->`, and every later plan of the contribution (a refresh, or any later planning task) edits that comment in place instead of posting a new one. An edit puts one line at the top, `Plan updated on <date> after a re-plan.`, and the Result marker is replaced, so the comment always says which Result it shows. The publisher lists the comments of the issue once (at most ten pages of 100; more fails visibly), picks the newest comment authored by the control App that carries the plan marker (or, on an issue from before the plan marker, a Result marker), and edits it with the rest of its body replaced; it posts only when there is none. A comment by anyone else is never edited, even with the marker, and older plan comments of an issue are left as they are. The comment also carries a hidden `<!-- upstreaming-plan-revision:<n> -->` marker (a comment without it counts as revision -1), and a plan is never written over a comment that shows a higher revision: that is a no-op with a log line, and the receipt says `stale`. Running the same Result again changes nothing, the update line included. The publisher fails when the App author is not given; the workflow token is never a fallback.

## When planning fails

A failed or interrupted planning run fails closed and is recovered by the controller. See [Recovery and Retries]({{ '/operations/recovery/' | relative_url }}).
