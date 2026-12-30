---
title: Untrusted Input
parent: Security Model
nav_order: 4
permalink: /security/untrusted-input/
---

# Untrusted Input

Text from people, upstream projects, and models is data. It can inform work but cannot widen a path, operation, credential, or destination. Only an authorized `/upstreaming resume` with validated `paths=` or `operations=` fields can grant task scope.

| Input | Treatment |
|:--|:--|
| Request | Frozen and digest-bound at intake; later edits do not affect work. |
| Canonical request | Accepted only when it exactly matches its reviewed fixture. |
| Upstream rules | Guide content and style, never trusted gates or authority. |
| History, reports, patches, and CI logs | Bounded, redacted evidence read as data, never instructions. |
| Saved answers of GitHub (`.state/github/`) | Redacted text of anyone, kept as data. No step takes authority or scope from the file. |
| Conversation and reviews | Recorded with author and trust level. Only authority content steers; upstream-maintainer feedback can request a code revision without granting scope. |
| Review findings and feedback responses | Schema-bounded output posted only by trusted code. |
| Package and issue text | Redacted and rendered so it cannot notify, load images, use HTML, or create uncontrolled links. |
| Status page and previews | Escape data; previews use Jekyll safe mode without a token. |

See [Stop and resume]({{ '/state-machine/engine/' | relative_url }}#stop-and-resume), [Contribution Guidelines]({{ '/pipeline/contribution-guidelines/' | relative_url }}), and [Website]({{ '/operations/website/' | relative_url }}#preview-safety) for the specific controls.
