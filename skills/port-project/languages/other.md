# JavaScript and other ecosystems

## Node.js and JavaScript

Little has been ported yet; what is known:

- Node.js publishes riscv64 builds through its unofficial-builds project only, and there is no static
  riscv64 Node.js. GitHub's JavaScript actions run with the runner's Node; a job that runs inside a
  riscv64 container whose image bundles its own static Node (for `/__e/node24`) breaks: use the
  upstream image (`quay.io/pypa/manylinux_2_39_riscv64`) directly, or fetch a SHA-256-verified riscv64
  Node in a dedicated BuildKit stage. Building Node from source does not fit a CI job.
- Native addons: `node-gyp` builds use the C and C++ rules of [c-cpp.md](c-cpp.md). Packages that ship
  prebuilt addons per platform (`prebuildify`, `@<scope>/<pkg>-linux-riscv64-gnu` optional
  dependencies, `napi-rs`) need a riscv64 entry in their platform list and a riscv64 build in their
  release, the way they build arm64.
- `npm` optional dependencies select by `os` and `cpu` (`riscv64`).

## Containers

- Every base image needs a `linux/riscv64` manifest; check it with `docker manifest inspect` or
  `docker buildx imagetools inspect`.
- Add `linux/riscv64` to the buildx `platforms` the project lists, with QEMU set up the way it already
  is for arm64.
- A builder-image repository (images that other repositories build in) is ported first, mirroring its
  closest aarch64 image (for example a riscv64 `centos-pypa-rust` image from
  `quay.io/pypa/manylinux_2_39_riscv64` and the riscv64 `rustup-init`), since the consumers expect the
  same contents.
- Docker Hub limits anonymous pulls per address (HTTP 429): a pull-through mirror avoids it, and a 429
  is a rerun, not a change.

## Monorepos with several languages

Read the file of each language the change touches. Scenario jobs that need secrets (an integration test
against a cloud service, a Kotlin binding test that signs) cannot pass on the fork: remove them on the
fork in one `{debug}` commit with the owner's approval, and keep the check jobs.
