---
title: Development
parent: Pipeline
nav_order: 4
permalink: /pipeline/development/
---

# Development
{: .no_toc }

Development turns a verified plan into a bounded patch that passes CI on the fork. Workers write and review code without destination credentials; trusted workflows push, validate, and observe it.

## Fork and task setup

Before planning, the controller provisions the contribution's fork in `riseproject-upstreaming` and its `riscv64-dev` branch at the bound upstream base. It verifies the fork identity, settings, inherited workflows (every one, whatever their number), and branch before recording them. It may reuse a matching recorded or legacy fork, but never an unrelated repository or fork network.

Provisioning uses narrowly scoped App tokens, retries temporary GitHub failures within policy, and sends definite or exhausted failures to a human. A worker cannot create a fork or branch. The [Transition Engine]({{ '/state-machine/engine/' | relative_url }}#fork-provisioning) is authoritative for recovery and branch-conflict behavior.

Each worker task is immutable and resolved by a trusted pre-agent step. It supplies the verified plan, complete contribution history, scoped checkout, pinned tools, and the riscv64 reproduction environment. The worker must not repeat an approach that history records as failed, rejected, or abandoned without new evidence. Before it edits, the worker reads the `port-project` skill (`skills/port-project/`), the porting knowledge the planner also reads, and follows it. The skill holds what applies to any port (what to change, how to test and release on riscv64, how to shape commits and answer reviewers); the worker prompt holds only how the work moves through this pipeline: the fork and its `{debug}` commits, the gates, the reports and the handoff.

## The review loop

A worker develops, commits, reproduces, and reviews one proposed series in one uncredentialed run. It uses the [reproduction image]({{ '/operations/reproduction-image/' | relative_url }}) on the isolated build daemon and returns bounded proposal evidence, a bundle and mbox, and a report. It has no credential that can push.

Before delivery, the worker runs fresh read-only reviewers in up to three rounds. Reviewers inspect the task, plan, history, final tree, and commit series from angles appropriate to the change: correctness, testing, scope, conventions, and when relevant security or performance. Findings are P0, P1, or P2. The worker fixes blocking and worthwhile P1 findings, then obtains a later review of the exact series it delivers.

The report records reviewed-series digests, findings and their disposition, rounds, and stop reason. A delivered patch requires at least one real review round, no open or deferred P0, and a final round for that exact series. If reviewers cannot run, the series is not accepted. The worker may instead return `needs_clarification` when only a human can decide; trusted code pauses the contribution and presents the question on the tracking issue.

## Reproduction evidence

The worker gate validates structure, scope, debug commits, commit rules, attribution trailers, series requirements, reproduction, and review-loop evidence. It compares both the mbox and claimed changed files with the actual pushed range. A failed post-push check leaves the branch intact but returns the contribution to repair with durable feedback.

Patch and ordinary `no_change` results require passing direct `docker run --platform linux/riscv64` evidence for the exact image. Answer-only feedback responses require no reproduction. Optional `gh act` evidence can assist diagnosis but does not replace direct reproduction. See [Contribution Guidelines]({{ '/pipeline/contribution-guidelines/' | relative_url }}) for commit and series checks.

## The push

A separate trusted push job verifies the task and proposal before minting its restricted push token. It fetches the exact fork and upstream commits into a fresh repository with a hard-coded Git configuration and checks every fetched object with `git fsck --strict`; the only check it relaxes is a malformed author or committer time zone, which old commits of real projects carry. It reconstructs the reviewed commits through GitHub's Git Data API so GitHub signs them under the App identity, pushes only with an exact-head lease, reads the branch back, and runs final scope and gate checks. Later feedback replies and CI reruns use their own narrowly scoped tokens when needed. The observed branch head is the proof of a landed push.

The scope check refuses symlinks, a new executable mode, and any change to `.gitmodules`. A submodule (gitlink) is admitted in one form only: an existing submodule of the upstream base, at a path in `allowed_paths`, moved to another commit, with `.gitmodules` unchanged. Adding, removing, or retyping one (a file that becomes a gitlink or the reverse) is refused. Each submodule commit any commit of the series records must be the tip of a branch or tag, or in the history of the default branch, of the GitHub repository that `.gitmodules` names at the base (an `https://github.com/` URL, or one relative to the upstream repository). The push job reads that repository anonymously over https, commits only, and never fetches the commit by its SHA, which GitHub would also serve from any fork of that repository. No step fetches submodule content into a checkout, and git runs with `submodule.recurse=false`.

After a successful push, trusted code opens or adopts the development PR and posts the review-loop summary. It may answer and resolve recorded development-PR feedback using the worker's bounded responses. These comments are best effort and never alter the patch's acceptance. A valid answer-only `no_change` result clears feedback and resumes observation of the unchanged head.

## Development PR and CI

The controller opens one marked PR from `riscv64-dev` to the matching fork base branch, then observes CI on its exact head. It uses pull-request checks associated with that PR, excludes publishing jobs, handles skipped and stale jobs appropriately, and reruns interrupted work within policy. A head with no visible CI run is retried by a bounded PR bootstrap; unresolved CI or PR-operation failures wait for a human.

Cancelled jobs are classified. Matrix fail-fast and concurrency cancellations do not count; unavailable runners, upstream-broken jobs, and other cancellations become repair input when appropriate. Workers may disable fork-only unavailable or upstream-inapplicable jobs in `{debug}` commits. Debug commits never go upstream and may change only the workflow files needed to make fork CI usable. A riscv64 job or a job changed by the series is never disabled as an upstream failure.

Fork workflows run only after provisioning verifies they are safe for events the pipeline can cause. Workflows using `pull_request_target`, `workflow_run`, or an unsafe write-capable job are disabled; safe read-only CI remains enabled. GitHub registers the workflows of a new fork in the background and cannot disable one it has not registered. Such a workflow does not hold provisioning: it is recorded in `workflows_to_disable`, and a later tick disables it once GitHub lists it. The detailed policy is `provisioning.workflow_problem`.

## Limits and recovery

`failed_tasks` bounds consecutive unsuccessful attempts and `task_total` bounds all tasks in a generation. Passing CI resets the consecutive failure count. Reaching either configured limit waits for a human; resume starts the relevant counter again, refresh creates a new plan from complete history, and park stops work. [Recovery and Retries]({{ '/operations/recovery/' | relative_url }}) defines the counters and recovery paths.

Infrastructure blockers are normalized into evidence and count under the same lifecycle rules.
