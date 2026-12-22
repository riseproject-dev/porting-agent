# Porting a Rust project to riscv64

Pure Rust builds and passes on riscv64 with current stable rustc, in every contribution so far,
`--deny warnings` and fat LTO included. The work is in the CI topology, the crates with native
code, and build time.

## Targets

- `riscv64gc-unknown-linux-gnu` (tier 2 with host tools) and `riscv64gc-unknown-linux-musl`.
  `riscv64-unknown-linux-gnu`, without `gc`, is not a Rust target.
- Install with `rustup target add riscv64gc-unknown-linux-gnu` for cross builds. On riscv64
  itself, use the `riscv64gc-unknown-linux-gnu` `rustup-init`, with `RUSTUP_TOOLCHAIN=<version>`
  and `--profile minimal` to skip components a `rust-toolchain.toml` asks for that may be missing
  on riscv64. The manylinux riscv64 image and Ubuntu have no cargo.
- A cross build needs a linker: `gcc-riscv64-linux-gnu` and
  `CARGO_TARGET_RISCV64GC_UNKNOWN_LINUX_GNU_LINKER=riscv64-linux-gnu-gcc`, or `cross`, or
  `cargo-zigbuild`, whichever the project uses for its other targets.

## Topology

Cross compile on x86_64, the way the project builds aarch64, s390x or ppc64le; that is usually a
one-line change. Compiling a large crate graph at `--release` under QEMU does not fit a job. To test
natively, build on x86_64 and install and test the artifact on `ubuntu-24.04-riscv` in a second job,
when the project tests its other architectures that way.

## maturin and PyO3

- `PyO3/maturin-action` accepts `target: riscv64` (or the full triple) for Linux. With `manylinux:
  2_31` or `auto`, it cross compiles in `ghcr.io/rust-cross/manylinux_2_31-cross:riscv64` on x86_64.
  With `2_39` it selects `quay.io/pypa/manylinux_2_39_riscv64`, which runs under QEMU and has hit a
  container pull bug (PyO3/maturin-action#481). `manylinux: auto` equals no `--manylinux` flag to
  plain maturin.
- Read the cross container's Dockerfile before enabling free-threaded (`3.14t`) or PyPy legs: what
  it holds decides whether they build.
- maturin-action uses the maturin version pinned in `pyproject.toml` unless `maturin-version` says
  otherwise. Moving from 0.x to 1.x changes CLI flags (`--universal2` became `target: universal2`,
  `--no-sdist` went away): check the pinned version before changing flags.
- `PYO3_USE_ABI3_FORWARD_COMPATIBILITY=1` lets an old PyO3 build for a newer Python.
- Install maturin from its riscv64 wheel on PyPI; never compile it.
- See [python/references/gotchas/rust-maturin-and-pyo3.md](python/references/gotchas/rust-maturin-and-pyo3.md).

## Crates with native code

- `-sys` crates build their C code with the target's C compiler: the cross toolchain needs it.
- Vendored OpenSSL (`openssl-src`) builds but takes long under QEMU; locally, build against the
  system `libssl-dev` (for example `--no-default-features --features native-tls`) and let CI build
  the real configuration.
- A crate that downloads a prebuilt native core (a V8, a WebRTC, an ONNX runtime) has no riscv64
  build path unless the vendor publishes one: check before planning. A crate pinned to a version
  that predates riscv64 support, or with a `compile_error!` on unknown targets, blocks the port
  until it is upgraded.
- Code that probes the host (a `build.rs` that runs `cygpath`) behaves differently under QEMU: gate
  OS-specific probes with `cfg(target_os)`.

## Build time and memory

- Under QEMU, validate with the dev profile and `CARGO_PROFILE_DEV_DEBUG=0`, or
  `CARGO_PROFILE_RELEASE_LTO=off`, and allow 20 to 60 minutes; let CI prove `--release`.
- Native wheel jobs that build manylinux and musllinux in sequence need `timeout-minutes` of 120.
- Linking test binaries of a large workspace on a small runner can run out of memory: `mold`
  (`rui314/setup-mold`), `CARGO_BUILD_JOBS=4` and `CARGO_PROFILE_DEV_DEBUG=0`.
- Validate with the project's `RUSTFLAGS` (`-D warnings`) when CI sets it.
