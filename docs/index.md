---
title: Home
nav_order: 1
permalink: /
---
{% assign base=site.baseurl %}

# RISE porting agent

[`riseproject-dev/porting-agent`](https://github.com/riseproject-dev/porting-agent) is the trusted control plane for RISC-V porting: it helps upstream projects in any language build, test, and release for Linux `riscv64`, including Python wheels.

An `upstreaming-request` starts a contribution. The controller commits lifecycle state in `.state/`, creates a `riseproject-upstreaming` fork, obtains a verified plan, and develops until CI passes on the exact head. On `/upstreaming submit-upstream`, trusted workflows remove debug commits, check `riscv64` and CI, and post a submission package with a prefilled pull-request link. A human opens an upstream pull request; the controller observes it, handles actionable review or CI failures, and verifies release coverage with a Linux `riscv64` wheel or asset.

## Start here

| Need | Read |
|:-----|:-----|
| Request or follow a port | [Pipeline]({{base}}/pipeline/), [Requests]({{base}}/pipeline/requests/) |
| Operate the repository | [Operations]({{base}}/operations/) |
| Audit credentials and isolation | [Security Model]({{base}}/security/) |
| See contributions | [Status]({{base}}/status/) |

## Safeguards

- `.state/` on `main` is lifecycle authority; only schema-valid state is published in a plain fast-forward commit. [State Publication]({{base}}/security/state-publication/)
- Pull-request validation is read-only and has no App private key, destination token, or package credential. [Credentials]({{base}}/security/credentials/)
- Pinned planner and worker workflows have no destination credentials. Trusted jobs verify and publish results; fresh read-only reviewer children review worker patches, repairs, revisions, and submission rewrites. [Agent Isolation]({{base}}/security/agents/)
- The [status page]({{base}}/status/) is regenerated from committed state when that state or its pages change.

## Pages

[Status]({{base}}/status/) has each contribution's lifecycle state and event log. [Pipeline]({{base}}/pipeline/) covers the contribution path. [Operations]({{base}}/operations/) covers setup, workflows, reproduction, recovery, retries, and the website. [Security Model]({{base}}/security/) covers authority, credentials, isolation, state publication, and untrusted input. [State Machine]({{base}}/state-machine/) is generated from `pipeline/lifecycle.py`: [Lifecycle Table]({{base}}/state-machine/table/), [decisions]({{base}}/state-machine/decisions/), [Transition Engine]({{base}}/state-machine/engine/), and [Known Gaps]({{base}}/state-machine/known-gaps/).

## Contributing to these pages

The Markdown files are under [`docs/`](https://github.com/riseproject-dev/porting-agent/tree/main/docs). Same-repository pull requests get a preview; [Website]({{base}}/operations/website/) describes it.
