# Adding riscv64 to a build

Most projects need no source change at all: in most contributions, C, C++, Cython, Rust and
Go code built and passed its tests on riscv64 unchanged, and the port was a workflow and
packaging change. Assume that, and only change sources when a riscv64 build proves you must.
When a source change seems needed, look for a toolchain or configuration cause first.

## Names

| Context | riscv64 is spelled |
|---|---|
| `uname -m`, Python `platform.machine()`, wheel tags, cibuildwheel `archs` | `riscv64` |
| Debian/Ubuntu `dpkg --print-architecture` | `riscv64` |
| Docker and OCI platforms | `linux/riscv64` |
| Go `GOARCH` | `riscv64` |
| Rust target triple | `riscv64gc-unknown-linux-gnu`, `riscv64gc-unknown-linux-musl` |
| GNU triple (gcc, binutils, autotools, Debian cross packages) | `riscv64-linux-gnu`, `riscv64-unknown-linux-gnu` |
| CMake `CMAKE_SYSTEM_PROCESSOR` | `riscv64` |
| Java `os.arch` | `riscv64` |
| Node `process.arch` | `riscv64` |
| C preprocessor | `__riscv` and `__riscv_xlen == 64` |

The Rust triple has `gc` and the GNU one does not: `riscv64-unknown-linux-gnu` is no Rust
target, and tools that map the triple to a container or toolchain (maturin-action) find none.

## Find every list of architectures

A project often names its architectures in more than one place: the workflow matrix,
`pyproject.toml` (`[tool.cibuildwheel.linux] archs`), a Makefile, a release script, a
goreleaser file, a Dockerfile `case`, a CMake processor check, a checker script that lists the
expected artifacts. Missing one of them makes the build select nothing, or a check fail, with
no error that names riscv64. Search for `aarch64`, `arm64` and `s390x` across the tree, and add
riscv64 next to each one that is about Linux builds.

Give riscv64 its own branch where the code has one per architecture. Do not fold it into an
`aarch64|arm64` alias: alias branches carry Arm assumptions.

Derive the architecture at run time where a template or script hard-codes one
(`dpkg --print-architecture`, `$(uname -m)` inside a cibuildwheel `before-all`), rather than
adding a riscv64 copy.

## Flags

- **Baseline is `rv64gc`.** Never a global `-march` with extensions, never `-march=native`.
  A build that adds `-march=native` on Linux breaks source installs on riscv64: guard it off
  for riscv64 and leave the others as they are.
- **x86-only tuning flags** (`-mtune=generic`, `-msse*`, `-mavx*`) are rejected by riscv64 GCC.
  They hide in patch files under `.github/` and in flag overrides as well as in build files.
  Override them for riscv64 only.
- **Extension code** is compiled per function or per file, and selected at run time: see
  [hand-written-code.md](hand-written-code.md).

## Atomics and libraries

- GCC on riscv64 implements some atomic operations (sub-word and 128-bit) through
  `libatomic`. A link error on `__atomic_*` symbols means `-latomic` is missing: link it the
  way the build already does for other architectures that need it (armv7, mips), or detect it
  with a configure check.
- Distribution package names change with the distribution of the image, not with riscv64: the
  manylinux riscv64 image is RHEL-family, Rocky 10 based (`dnf`, `libpq-devel` instead of
  `postgresql-devel`). Branch on the distribution where the install line is shared with older
  images.
- Build exactly the dependency version the project needs: a system library that is older
  than the project requires fails late.

## Autotools

`config.guess` and `config.sub` older than about 2018 do not know riscv64: `configure` fails
with "cannot guess build type". Use the versions from the system (`autoreconf -fi`, or the
`gnu-config` package) rather than committing new copies, unless the project vendors and
updates them itself.

## CMake

- CMake 4 removed compatibility with `cmake_minimum_required` below 3.5. A PyPI `cmake` wheel
  of version 4 breaks old projects on every platform, not only riscv64. The cross-platform
  workaround is `CMAKE_POLICY_VERSION_MINIMUM=3.5` in the environment for all platforms.
- CMake 4.5 breaks `${ARGV}` forwarding in helper functions; `${ARGN}` works back to 3.15.
- Pass extra options through `CMAKE_ARGS` rather than editing `CMakeLists.txt`.
- Probe extension flags with `check_cxx_compiler_flag` so a kernel compiles only when the
  toolchain supports it, and keep the project's documented compiler floor working.

## Meson

Tests time out at 30 seconds by default; riscv64 (native or QEMU) needs more:
`meson test --timeout-multiplier N`, on the riscv64 rows only.

## Bazel

Bazel publishes no riscv64 release binary: a Bazel-built project needs Bazel bootstrapped
from source on riscv64, or cross compilation. On public runners, use the project's own
`--config` for Linux, `--build_tests_only`, and scope warning exemptions with
`--per_file_copt` to the one unmodified upstream file that needs them, so `-Werror` stays on
every file you change.

## Make

Recursive Makefiles must call `$(MAKE)`, not `make`, or the jobserver falls back to `-j1` (four
times slower under QEMU).

## Containers and images

- Check that every base image has a `linux/riscv64` manifest before adding the platform.
- When only riscv64 needs a different way to get a dependency in a Dockerfile, add a BuildKit
  stage selected by `TARGETARCH`, and verify the download with a SHA-256: BuildKit skips the
  unused stages, so the other architectures build unchanged.
- Point end-of-life Debian images at `archive.debian.org` only when the build needs that image.

## Toolchain minimums

| Toolchain | riscv64 notes |
|---|---|
| GCC | 13 and 14 on Ubuntu 24.04, 16 on Debian forky. Bitmanip and vector intrinsics from about 14; function `target` attributes for extensions from 14 |
| Clang | 18 on Ubuntu 24.04, 21 on Debian forky; extension target attributes from about 20 for the crypto extensions |
| Go | `GOARCH=riscv64` since 1.14; cgo works |
| Rust | `riscv64gc-unknown-linux-gnu` is tier 2 with host tools |
| JDK | OpenJDK has a riscv64 port since JDK 19 (JEP 422); check that the distribution the project uses publishes a riscv64 build of its version |
| Node.js | riscv64 builds come from the unofficial-builds project only, and there is no static build |

Check the minimum the project documents, and match the compiler version upstream CI uses
rather than patching code for an older one.
