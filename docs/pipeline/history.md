---
title: Reports and History
parent: Pipeline
nav_order: 6
permalink: /pipeline/history/
---

# Reports and History
{: .no_toc }

Every task starts with what the contribution already learned: plans, attempts, patches, relevant CI output, feedback, and owner direction. This prevents a planner or worker from starting over.

## Reports and patches

Every patch, repair, revision, and rewrite task uploads a bounded `report.json` in its `porting-out` artifact. It records the attempted approach, evidence, outcomes, open work, verification, and, for a delivered series, its review loop. The worker gate requires a report whenever the task has history or delivers a series; the last review round must cover that exact series and leave no P0 open.

The reconciler stores report evidence for every Result it folds, including rejected, stale, blocked, malformed, and late attempts. If a result supplies no usable report, its evidence says so. A run with no Result has no report. Rejected plans are likewise retained with their rejection reason.

Report evidence also preserves the patch: a landed branch range, or for an unpushed attempt its proposal and readable bounded mbox. It is evidence for inspection, not a mechanism for applying changes. Known deviations are listed in [Known Gaps]({{ '/state-machine/known-gaps/' | relative_url }}).

## CI output

CI evidence records job outcomes. While preparing history, the controller retains the ends of relevant failing-job logs within configured limits. Unavailable logs are recorded as such; transient failed reads are retried before history is built. This gives a repair worker enough failure evidence without treating an absent log as a test result.

## Task history

Every task file points to an immutable, schema-validated `work_history` record at the pinned control commit. A trusted pre-agent step fetches and verifies it before the model reads it.

History includes:

- task identity, generation, revision, starting heads, and involved repositories and pull requests;
- all plans, with the current plan identified;
- a chronological timeline of earlier reports, patches, CI evidence, questions, feedback, and submission verdicts;
- tracking-issue, development-PR, and upstream-PR conversation;
- source evidence ids and completeness information.

History spans all generations, including work before a refresh. It is not summarized merely to fit a size limit. Long records remain addressable through their evidence files; `skills/reading-state/SKILL.md` explains how agents inspect them safely.

## Conversation and trust

For active contributions, the controller records changed tracking-issue, development-PR, and upstream-PR descriptions, comments, reviews, inline feedback, and relevant timeline events. The ledger is append-only: edits and deletions create later versions instead of erasing earlier ones.

Conversation identifies author, GitHub association, role, and trust level. Only command-authority content directs the pipeline. Upstream maintainers and the public provide untrusted research or review input; bots are also untrusted. Workers decide how to act within their task's allowed scope. Upstream-maintainer review can request a revision task; development-PR feedback is handled as the worker's task directs.

All conversation is bounded, redacted, and treated as untrusted data. It cannot widen paths, operations, or credentials. See [Untrusted Input]({{ '/security/untrusted-input/' | relative_url }}).
