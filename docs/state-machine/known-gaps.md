---
title: Known Gaps
parent: State Machine
nav_order: 4
permalink: /state-machine/known-gaps/
---

# Known gaps between the code and the table
{: .no_toc }

The [Lifecycle Table]({{ '/state-machine/table/' | relative_url }}) is the contract. This is the operational list of known divergences and accepted risks. Remove an entry in the change that resolves it.

## A question of a submission rewrite is a failed verdict

A rewrite worker must report a question as a failed rewrite because handoff has no clarification row. Add a handoff clarification wait and include the question in its reminder.

## Release acceptance has no recorded PyPI contract

Records do not yet persist the target release matrix, so live release checks use distributions or GitHub-release fallback. Produce the contract and decide the terminal path when release verification is impossible.

## Release verification does not run the install probe

Release observation reads metadata and provenance but does not download, install, or import artifacts. Decide whether acceptance requires the trusted probe, then run it before `verify_release`.

## Release coverage is read from PyPI and GitHub releases only

Projects using other release channels cannot be verified, and fallback artifact checks are name or tag based. Add readers and trusted artifact checks for plan-declared release channels.

## A workflow decision holds until the controller configures the workflows again

A pushed workflow, or an inherited one GitHub registers only after provisioning (`workflows_to_disable`), can run before the next controller workflow scan disables it. Recheck fork workflows after every push, or explicitly accept the throwaway-fork risk.

## Shared runner tool directories still need hardening

Standard AWF shares writable tool and home paths with later credentialed runner steps. Make executable paths read-only and remove workspace-controlled code or configuration from credentialed post-steps.

## The build daemon runs with seccomp and AppArmor unconfined

The rootless build daemon needs relaxed confinement, widening the kernel attack surface beyond the agent container. Replace it with a confined runtime or record an accepted-risk decision.

## Workflow commands in the agent step's output are not suspended

The current stop-command wrappers do not cover Pi's own step, so agent output can issue harmless-but-unwanted Actions commands. Suspend commands inside that step when supported and remove ineffective wrappers.

## An accepted Result whose report cannot be stored pauses the contribution

A report-storage error pauses the contribution and makes the accepted Result late on the next tick. Add a table outcome that folds the Result with recorded report loss, if that behavior is desired.

## A push that landed and whose Result is lost is recorded without its checks or its report

A runner lost after push can leave a head discovered later without post-push checks or its worker report. Persist push outcome before checks and inspect the branch when an unobserved task ends without a Result.

## A failure of the pipeline after the agent is charged to the task

Only selected post-agent pipeline failures reallocate without a charge; other infrastructure failures consume task budgets. Classify all contribution-independent post-agent failures consistently. A submodule repository that cannot be read when the push job checks a submodule commit is one such failure: the pushed patch is rejected and the repair is charged.

## The review loop's verdict is reported by the run it reviews

The worker reports its own review loop and trusted code can only validate its claimed structure. Obtain independent reviewer evidence or explicitly accept that trust boundary.

## The review loop comment is posted once, without retry

Posting the review summary after a push is best effort and has no receipt or retry. This is an accepted non-lifecycle behavior.

## Edits whose last editor is unknown, and thread state

REST does not identify the last editor or expose review-thread state, so some edited upstream content is conservatively untrusted. Record GraphQL edit and thread state.

## Failed GitHub calls are counted across effects

`github_failures` can carry failures from one effect into another and mix failed reads with failed calls. Reset it when a step ceases to be due and separate effect-call exhaustion from read failures.

## The observed development head never reaches the tick

The tick expects a development marker that observations do not write, so it can schedule work from a stale head. Mark development observations or read the head from the entries already produced.

## A review written while a worker runs is lost when the worker pushes

Feedback written during an unobserved running state can be bound to the old head and never collected after a push. Bind feedback to the branch head at write or observation time.

## The HTTP cache is restored from a cache every job on main can write

A main-writable cache can forge a validator-backed GitHub response that a 304 accepts. Sign the cache with a tick-only key or further isolate agents from runtime credentials.

## A planner or worker run queued for a runner is waited for until GitHub cancels it

A listed run that has not started has no controller deadline. Decide a bounded queue wait and whether the controller cancels and reallocates it without charge.

## A run whose id is lost is looked for among the newest hundred

The run of a requested task whose run id was not recorded is found by name in the newest 100 runs only, and a late Result of an earlier task without a run id is not found. Record the run id before the dispatch can be lost.

## A launch whose state commit is not pushed can be launched again

A dispatch can succeed before its state commit push fails, leaving a short window for duplicate dispatch. Persist or directly read the dispatch receipt before launching again.

## The shared code and the controller are one package

Planner and worker foundations import controller modules in cycles, so shared code cannot be separated safely. Move functions to their owning modules, then split a dependency-one-way shared package.

## The status of a tracking issue depends on a GitHub preview and is set after the state commit

Status projection is best effort, uses a preview API, and can temporarily differ from lifecycle state. This is accepted for lifecycle purposes until the API stabilizes.

## The links footer can overwrite an edit made while it is written

GitHub has no conditional issue-description write, so a concurrent edit can be overwritten by the footer update. This is accepted until conditional writes exist.

## The fork resources of a contribution withdrawn for a deleted tracking issue are kept

`withdraw_deleted_issue` closes the record but leaves fork resources and any development PR. Cleanup is an operator action and is not a lifecycle transition.

## Readings to confirm

The controller follows the literal table reading for pause-version checks, pending feedback, task recovery, interrupted-CI reruns, effect read-backs, release candidates, package text, and legacy plan schemas. These readings are current behavior, not new lifecycle rows; record a decision before changing one.

## A resume of a clean head whose CI cannot be dispatched asks again at once

A `clean_head_ci_missing` resume can immediately return to the same wait because the recorded workflow remains undispatchable. Restart its bounded wait or rebuild the upstream branch before asking again.

## A Result whose development PR cannot be opened loses its verdict

When opening the first development PR exhausts retries, the pushed Result is cleared before its pass or fail verdict is folded. Preserve that verdict across the wait and subsequent PR opening.
