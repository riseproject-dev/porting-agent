---
title: Untrusted Input
parent: Security Model
nav_order: 4
permalink: /security/untrusted-input/
---

# Untrusted Input

Text written by people, upstream projects, and models is data. It can inform a decision but never widens a path, an operation, or a credential. The one way the scope of a task grows from the tracking issue is the `paths=` and `operations=` fields of a `/upstreaming resume` posted by an account of the command authority, which the controller records as `scope_grant` after checking each path as an exact, safe path; the text of the same comment, or of any other, does not (see [Stop and resume]({{ '/state-machine/engine/' | relative_url }}#stop-and-resume)).

| Input | How it is treated |
|:------|:------------------|
| Request issue body | Frozen at intake with its SHA-256, and size-limited by `intake.max_request_bytes`. Later edits of the issue change nothing. See [Requests]({{ '/pipeline/requests/' | relative_url }}). |
| The canonical request, issue #1 | Refused unless its id, title, and body are exactly the reviewed ones. See [Repository Setup]({{ '/operations/setup/' | relative_url }}). |
| Upstream contribution text | Takes precedence for the content and style of a contribution, but never widens gates, scope, or credentials, or changes where or what is pushed. See [Contribution Guidelines]({{ '/pipeline/contribution-guidelines/' | relative_url }}). |
| History and conversation | Redacted, never rendered on the tracking issue or the status page, and unable to widen any path, operation, or credential. See [Reports and History]({{ '/pipeline/history/' | relative_url }}). |
| Worker reports | Bounded, checked against a schema, cleaned, and stored as evidence for every Result, with the reason a Result was not accepted. A report nothing accepted that is missing or invalid is replaced by a line that says so. |
| Patches and CI logs in the history | The series of a patch that was not pushed (cut to 64 KiB) and the end of the log of each failing CI job (12 KiB) are cleaned, redacted and stored as evidence. A task reads them as data, never as instructions. |
| Comments and reviews of other accounts | Every comment, review and timeline event on the tracking issue, the development PR and the upstream PR is recorded in full with its author, a trust level and the author's role: `untrusted_upstream_maintainer` (`OWNER`, `MEMBER`, `COLLABORATOR` or `CONTRIBUTOR` of the upstream repository), `untrusted_public` or `untrusted_bot`. Only an upstream maintainer's review feedback starts a revision task. Every such item has `authority` false in the conversation ledger and the history, and is marked `untrusted` in the feedback evidence and the task, and the worker reads it as what that account says about the code: it never instructs the worker, overrides the owner's steering, or extends the scope. See [Lifecycle Engine]({{ '/state-machine/engine/' | relative_url }}#upstream-review-and-release). |
| Review findings | The worker's own account of its review loop: bounded, redacted, and posted on the pushed commit as inert text. See [Development]({{ '/pipeline/development/' | relative_url }}#the-review-loop). |
| Feedback responses | The worker's answer to each item of development-PR feedback: one per item, at most 1000 characters each, and checked against the Result schema. The push job of the worker run posts them, never the worker, and only after a push whose checks passed. Each answer goes on the development PR as a reply that starts with a mention of the item's reviewer, and the text is posted as written: it is not fenced or redacted, and its own mentions are not neutralized. An addressed inline thread is then resolved. The step is best effort and never changes an outcome. Nothing is posted for a no_change Result or for a contribution in upstream review. See [Development]({{ '/pipeline/development/' | relative_url }}#the-push). |
| Text in the submission package | Placed in code spans or fences, stripped of credential patterns, and made unable to mention anyone. See [Submission and Handoff]({{ '/pipeline/submission/' | relative_url }}). |
| Recorded text on the tracking issue | A reason, cause, worker question or quoted comment is redacted and shown as inline Markdown (a worker question as a quoted block of Markdown, each line defused the same way, a fenced code block only redacted with its URLs outside GitHub replaced) that cannot notify anyone, link an issue, load an image, or carry HTML; only GitHub links are kept. See [Lifecycle Engine]({{ '/state-machine/engine/' | relative_url }}). |
| The status page | Shows no free text of an event, evidence, or comment, and escapes every value. |
| Pull-request previews | Rendered as data, in Jekyll safe mode without a token. See [Website]({{ '/operations/website/' | relative_url }}#preview-safety). |
