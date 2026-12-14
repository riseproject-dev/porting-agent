---
title: Reproduction Image
parent: Operations
nav_order: 3
permalink: /operations/reproduction-image/
---

# Reproduction Image
{: .no_toc }

`image.yml` and `image/` own the exact-base, `linux/riscv64` reproduction image the worker builds and tests in. The workflow also verifies the published image anonymously by its exact digest.

## Publishing

The workflow builds `ghcr.io/riseproject-dev/porting-agent/ubuntu-24.04-riscv` from the exact `linux/riscv64` digest of `ghcr.io/riseproject-dev/riscv-runner/runner/ubuntu-24.04:prod`. It runs every Wednesday at 06:00 UTC, on every push to `main` that changes `image/` or `.github/workflows/image.yml`, and on demand. It publishes the tags `latest` and `ubuntu-24.04-<first 12 hex digits of the base digest>`, and records the base name and digest in the `org.opencontainers.image.base.name` and `org.opencontainers.image.base.digest` labels. Pull requests against `main` that change the same paths build the image without pushing it, and the verification below runs only when the image is pushed. The worker pulls `latest` and resolves it to its exact digest.

## Availability to the agents

Before the planner or worker agent starts, `scripts/build_daemon.sh` starts the agents' isolated build daemon and pulls `latest` into it, anonymously, in a short-lived container that holds no credential. It resolves the tag to its exact digest, checks that the image runs with `uname -m` reporting `riscv64` under the runner's QEMU binfmt, and writes the exact reference to `/tmp/gh-aw/agent/reproduction-image`. The agent's `docker` then runs that image with no further pull. See [Agent Isolation]({{ '/security/agents/' | relative_url }}#the-build-daemon).

## Why `riscv64` only

The image is intentionally `riscv64`-only.

- Every Docker pull and local image inspection passes `--platform linux/riscv64`.
- Base-index inspection selects exactly one Linux `riscv64` manifest before extracting its digest.
- Dockerfiles rely on that exact manifest plus Buildx `platforms: linux/riscv64`, so they carry no constant `FROM --platform` flag.

## Verification after publishing

After publishing, the workflow:

1. logs out of GHCR and removes Docker authentication;
2. pulls and inspects the exact output digest anonymously;
3. checks that the RepoDigest identity matches;
4. checks that `uname -m` reports `riscv64` under QEMU.

The anonymous check is required because the image has no host-amd64 manifest.

For the image's contents and the restricted `run.sh` runner, see the [image README](https://github.com/riseproject-dev/porting-agent/blob/main/image/README.md). The planner and worker resolve the same public image in their build daemon and pass its exact digest to Docker; see [Development]({{ '/pipeline/development/' | relative_url }}#reproduction-evidence).
