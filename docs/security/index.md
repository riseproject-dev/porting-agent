---
title: Security Model
nav_order: 5
permalink: /security/
has_children: true
---

# Security Model

## Separation of authority

The porting agent separates trusted authorization and remote effects from model judgment.

- Trusted code authorizes and performs every remote effect. Models plan, write patches, and review; they never hold a destination credential. The commits a worker writes are pushed to its one fork by a trusted job of its run before their content is checked, which is an accepted risk (see [Agent Isolation]({{ '/security/agents/' | relative_url }}#the-push-of-a-worker-run)).
- Lifecycle state, tracking issues, workflow runs and their artifacts, and remote operation receipts have distinct ownership.
- Every remote effect binds the exact repository identity, contribution revision, Git head, and verified readback.

## Trust boundaries at a glance

| Component | Runs as | Sandbox | Credentials | Writes |
|:----------|:--------|:--------|:------------|:-------|
| Controller | Trusted workflow | n/a | Read-only control App token for its reads; control App tokens, each scoped to one purpose (see [Credentials]({{ '/security/credentials/' | relative_url }})) | `.state/` on `main`, tracking issues, workflow dispatches, among them one planner or worker run per task |
| Planner | Agentic workflow | None, operator-approved | Scoped read-only `GITHUB_TOKEN`; no App key | One `porting-out` artifact |
| Worker | Agentic workflow | None, operator-approved | No destination credential; the model provider key is removed before tools run | One `porting-out` artifact, whose commits its run's push job pushes |
| Worker review children | Foreground sub-agents of the worker process | None, read-only tools | None; they inherit the provider and the credential-free environment | Findings returned to the worker |
| Worker push job, handoff, provisioning, and development PR jobs | Trusted workflows, no model | n/a | Destination tokens for one fork, except an organization-wide token that only creates a missing fork; each after state checks (the worker push job checks the content of what it pushes after the push). Control App tokens for the tracking-issue comment and the follow-up controller dispatch | The fork and its pull requests, the tracking issue for the package, and one follow-up controller dispatch |
| Website | Trusted workflow, no model | Jekyll safe mode for previews | Pages and read tokens | The Pages deployment, and one preview comment |

Pull-request validation is read-only. It receives no App private key, destination token, package credential, or state-publisher environment.

## Accepted risks and open gaps

The push of a worker run can put arbitrary content on one fork, and in upstream review on the head of a live upstream pull request, until a human notices; the owner accepts this risk, and [Agent Isolation]({{ '/security/agents/' | relative_url }}#the-push-of-a-worker-run) states what bounds it. The forks' organization must hold no secrets that fork CI can read, which the pipeline does not verify (see [Credentials]({{ '/security/credentials/' | relative_url }}#what-the-forks-organization-must-not-hold)).

The [Known Gaps]({{ '/state-machine/known-gaps/' | relative_url }}) page records every place where the code does not yet match the lifecycle table, including the accepted risks of the agents:

- [The planner and worker agents run on the runner, outside the sandbox]({{ '/state-machine/known-gaps/' | relative_url }}#the-planner-and-worker-agents-run-on-the-runner-outside-the-sandbox)
- [The review loop's verdict is reported by the run it reviews]({{ '/state-machine/known-gaps/' | relative_url }}#the-review-loops-verdict-is-reported-by-the-run-it-reviews)
- [Workflow commands in the agent step's output are not suspended]({{ '/state-machine/known-gaps/' | relative_url }}#workflow-commands-in-the-agent-steps-output-are-not-suspended)
- [A workflow decision holds until the next provisioning or development PR run]({{ '/state-machine/known-gaps/' | relative_url }}#a-workflow-decision-holds-until-the-next-provisioning-or-development-pr-run)
- [Provisioning and development PR operations validate the checked-out state only]({{ '/state-machine/known-gaps/' | relative_url }}#provisioning-and-development-pr-operations-validate-the-checked-out-state-only)

## Pages

| Page | Contents |
|:-----|:---------|
| [Credentials]({{ '/security/credentials/' | relative_url }}) | The two Apps, and which job mints which token. |
| [Agent Isolation]({{ '/security/agents/' | relative_url }}) | The sandbox, network, tools, and credentials of each agent. |
| [State Publication]({{ '/security/state-publication/' | relative_url }}) | How `.state/` reaches `main`. |
| [Untrusted Input]({{ '/security/untrusted-input/' | relative_url }}) | How requests, upstream text, history, reviews, and previews are treated as data. |
