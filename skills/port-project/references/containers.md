# Containers

## Images

- Every base image needs a `linux/riscv64` manifest; check it with `docker manifest inspect` or
  `docker buildx imagetools inspect`.
- Add `linux/riscv64` to the buildx `platforms` the project lists, with QEMU set up the way it
  already is for arm64.
- A builder-image repository (images that other repositories build in) is ported first, mirroring
  its closest aarch64 image (for example a riscv64 `centos-pypa-rust` image from
  `quay.io/pypa/manylinux_2_39_riscv64` and the riscv64 `rustup-init`), since the consumers expect
  the same contents.

## JavaScript actions in a riscv64 container

A job that runs inside a riscv64 container whose image bundles its own static Node (for
`/__e/node24`) breaks, since no static riscv64 Node.js exists (see
[../languages/javascript.md](../languages/javascript.md)). Use the upstream image
(`quay.io/pypa/manylinux_2_39_riscv64`) directly, or fetch a SHA-256-verified riscv64 Node in a
dedicated BuildKit stage.

## Registries

Docker Hub limits anonymous pulls per address (HTTP 429): a pull-through mirror avoids it, and a 429
is a rerun, not a change.
