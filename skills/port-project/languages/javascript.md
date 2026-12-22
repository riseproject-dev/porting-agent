# JavaScript and Node.js

Little has been ported yet; what is known:

## Node.js

- Node.js publishes riscv64 builds through its unofficial-builds project only, and there is no
  static riscv64 Node.js. Building Node from source does not fit a CI job: fetch a SHA-256-verified
  riscv64 build instead.
- GitHub's JavaScript actions run with the runner's Node. Running them inside a riscv64 container
  needs care: see [../references/containers.md](../references/containers.md#javascript-actions-in-a-riscv64-container).

## Native addons

- `node-gyp` builds use the C and C++ rules of [c-cpp.md](c-cpp.md).
- Packages that ship prebuilt addons per platform (`prebuildify`,
  `@<scope>/<pkg>-linux-riscv64-gnu` optional dependencies, `napi-rs`) need a riscv64 entry in their
  platform list and a riscv64 build in their release, the way they build arm64.

## Dependencies

- `npm` optional dependencies select by `os` and `cpu` (`riscv64`): a package with per-platform
  optional dependencies and no `riscv64` one installs nothing native on riscv64.
