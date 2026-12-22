---
title: Reproduction Image
parent: Operations
nav_order: 3
permalink: /operations/reproduction-image/
---

# Reproduction Image
{: .no_toc }

`image.yml` and `image/` define the exact `linux/riscv64` image used to reproduce worker builds and tests.

## Publishing and use

The workflow builds from the pinned riscv64 manifest of `ghcr.io/riseproject-dev/riscv-runner/runner/ubuntu-24.04:prod`. It runs weekly, for relevant changes to `main`, for matching pull requests without publishing, and on demand. Published images receive `latest` and a base-digest tag, plus OCI labels naming the exact base.

Before a Planner or Worker starts, trusted setup pulls `latest` anonymously into its isolated build daemon, resolves its digest, verifies `uname -m` is `riscv64`, and writes the exact image reference for the agent. The agent's Docker client does not pull another image. See [Agent Isolation]({{ '/security/agents/' | relative_url }}#the-build-daemon).

## Platform and verification

All inspection and pulls explicitly select `linux/riscv64`. Dockerfiles and Buildx use that single manifest, rather than a constant `FROM --platform` flag.

After publishing, the workflow removes authentication, pulls the exact output digest anonymously, verifies its RepoDigest identity, and confirms riscv64 under QEMU. This is required because the image has no host-amd64 manifest.

The [image README](https://github.com/riseproject-dev/porting-agent/blob/main/image/README.md) describes its contents and runner. [Development]({{ '/pipeline/development/' | relative_url }}#reproduction-evidence) describes the evidence a worker must return.
