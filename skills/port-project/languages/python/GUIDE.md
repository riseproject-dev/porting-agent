# Porting a Python project to riscv64

A Python project with compiled code ships riscv64 when its release builds `riscv64` wheels for
manylinux (and musllinux, when it ships musllinux for the other architectures), and publishes
them with the others. A pure-Python project (`py3-none-any` wheels only) already installs on
riscv64: there is nothing to port. Read [the skill](../../SKILL.md) first: everything there
applies, and this guide adds what is specific to Python.

The gotchas under [`references/gotchas/`](references/gotchas/), routed by
[references/gotchas-index.md](references/gotchas-index.md), were learnt building riscv64 wheels in
the RISE python-wheels repository. Most of them are about cibuildwheel, the manylinux_riscv64
images, maturin, native dependencies and tests, and hold for an upstream port. Rules that are
specific to that repository are in [python-wheels-repo.md](python-wheels-repo.md) and do not apply
here.

## Find the topology

| The project builds aarch64 wheels | Add riscv64 |
|---|---|
| With cibuildwheel on `ubuntu-latest` through QEMU (`CIBW_ARCHS_LINUX: aarch64 ...`, `docker/setup-qemu-action`) | `riscv64` in the same `CIBW_ARCHS_LINUX` (or `archs`) list |
| With cibuildwheel on `ubuntu-24.04-arm` | a `ubuntu-24.04-riscv` row in the same matrix |
| With maturin-action cross containers (`target: aarch64`, s390x, ppc64le) | `target: riscv64` (or `riscv64gc-unknown-linux-gnu`) in the same list, see [../rust.md](../rust.md) |
| With `uraimo/run-on-arch-action` or a hand-driven `docker run --platform` | the riscv64 platform in the same list |

Exceptions, with evidence: free-threaded wheels (`cp313t`, `cp314t`) crash or hang on threaded
tests under QEMU and need the native runner; very large builds do not fit QEMU (see
[../../references/github-ci.md](../../references/github-ci.md)).

## cibuildwheel

- **Versions.** cibuildwheel supports riscv64 from 3.1. Known to work: 3.2.1, 3.3.0, 3.4.1,
  4.2.1, 4.3.x and 4.4.0. Read the release notes of every version between the pinned one and the
  one you need: 3.0 changed defaults (PyPy off, no `auto32`, manylinux_2_28 images), 4.x dropped
  `cp313t` and old Pythons. Use 3.4.1 for a project that still supports Python 3.8, and keep 3.3.0
  for one that ships `cp313t`.
- **Its host.** cibuildwheel 3.1.2 and later needs a host Python 3.11 or newer; the wheels it
  builds can still be older (cp310 inside the image). On the native runner with the system pip
  24.0, cibuildwheel 4.4.0 needs pip 26.2 or newer: upgrade pip, or stay on 4.3.5.
- **The action** publishes exact tags only: `pypa/cibuildwheel@v4.4.0`, never `@v4`.
  `joerick/cibuildwheel` is the same action under its old name.
- **Images.** Leave `CIBW_MANYLINUX_RISCV64_IMAGE` unset: cibuildwheel 3.x and later select
  `quay.io/pypa/manylinux_2_39_riscv64` and `quay.io/pypa/musllinux_1_2_riscv64`. The manylinux
  image is RHEL-family (`dnf`), ships CPython 3.11 to 3.15, and auditwheel tags its wheels
  `manylinux_2_31_riscv64.manylinux_2_39_riscv64`. It has no PyPy: leave `pp*` out of riscv64.
- **Selectors.** `CIBW_BUILD=cp314-*` with the hyphen; `cp314*` also matches `cp314t`, which doubles
  the work under QEMU.
- **Scope riscv64 settings** with `[[tool.cibuildwheel.overrides]] select = "*-manylinux_riscv64"`.
  An override's `environment` replaces the base one, it does not merge: repeat the base entries.
- **Every list.** Add riscv64 to the workflow matrix and to `[tool.cibuildwheel.linux] archs` when
  both exist; cibuildwheel selects nothing for riscv64 when one is missing.
- **Build in place** (`*.so`, `build/` left in the tree) leaks between the interpreters one job
  builds in sequence: clean in `before-build`.
- **Test-only tools** go in `test-requires`, not `before-build`.

## Python on the native runner

- **Interpreters** come from `actions/setup-python` (see
  [../../references/github-ci.md](../../references/github-ci.md#a-runner-gap-is-a-runner-bug)):
  the toolcache already has CPython 3.10 or 3.11 to 3.15, and the RISE mirror covers the rest.
- **pip 24.0**, the system pip of Ubuntu 24.04 and of some toolcache builds, does not recognize
  `manylinux_2_31_riscv64` and newer tags: it builds maturin, cmake or the project's own
  dependencies from sdist, or refuses the built wheel. Run `python -m pip install --upgrade pip`
  as its own step before installing anything. This bit in more than 20 contributions.
- **PEP 668.** The system Python is externally managed: create a venv
  (`python3 -m venv "$RUNNER_TEMP/venv"`, activated with `.` so it works in `/bin/sh`), outside the
  checkout, and add its `bin` to `$GITHUB_PATH` on riscv64 only when later steps need it.
- **Inside a container** on the runner, `actions/setup-python` is not needed for the build: gate it
  off where the build happens in the container.

## Dependencies and the RISE index

- Audit every direct and transitive build and test dependency against both public PyPI and
  `https://pypi.riseproject.dev/simple`, for every interpreter and libc of the riscv64 matrix:
  read the actual file names and wheel tags, not only whether the package page exists.
- Most build and test dependencies resolve from public PyPI as riscv64 or pure-Python wheels
  (cmake, maturin, ninja, multidict, cramjam and many more). Check the real resolver logs of a
  riscv64 run for sdist downloads before deciding anything.
- When public PyPI has no compatible wheel but `https://pypi.riseproject.dev/simple` has one, add
  both `PIP_EXTRA_INDEX_URL=https://pypi.riseproject.dev/simple` and `PIP_PREFER_BINARY=true` to the
  narrowest environment that reaches that resolver: the step `env` for native pip,
  `CIBW_ENVIRONMENT` for the build, `CIBW_TEST_ENVIRONMENT` for the tests. Never `PIP_ONLY_BINARY`:
  source fallback stays. uv does not read pip's variables: set its index settings too.
- On the other rows, give such variables valid neutral values (`PIP_PREFER_BINARY=false`), never
  empty strings, which pip and uv reject; or set them on the riscv64 row only.
- Prefer removing a test dependency group that riscv64 does not need to adding the index for it.
- Verify from CI that each such dependency then resolves as a wheel, not an sdist.
- Comment the extra index with the upstream issue whose fix removes it (for example NumPy's wheels).
- Heavy native dependencies: `scipy-openblas32` from PyPI for BLAS and LAPACK, instead of building
  OpenBLAS.
- Do not install twine, Poetry or other heavy tools in riscv64 jobs: they pull sdist-only
  cryptography and build Rust. Run them on x86_64.
- conda-forge has `linux-riscv64` for a few Python versions only: read the repodata before writing a
  matrix.

## Build backends

- setuptools: the distribution's setuptools (68 on Ubuntu 24.04) fails on modern metadata; build in
  an isolated environment as cibuildwheel does. Parallelize `build_ext` (`-j`, or
  `DIST_EXTRA_CONFIG` with `[build_ext] parallel=4`, an integer) to fit time budgets; it
  parallelizes across extensions, not files.
- scikit-build, scikit-build-core, meson-python: pass options through the environment
  (`CMAKE_ARGS`), not by editing the build files. CMake 4 from PyPI breaks old projects on every
  platform (see [../../references/build-systems.md](../../references/build-systems.md#cmake)).
- maturin and setuptools-rust: see [../rust.md](../rust.md).
- Projects that stage sources from outside the package directory: build the sdist first and point
  cibuildwheel at it, to keep build isolation.

## Tests

- Test the installed wheel, not the checkout: `CIBW_TEST_SOURCES` or `pytest --pyargs` from outside
  the tree, or the uncompiled package shadows the extension. See
  [references/gotchas/testing-and-shadowing.md](references/gotchas/testing-and-shadowing.md).
- `--parallel-threads` and `pytest-xdist` under QEMU: fewer workers, and native for free-threaded
  builds.

## uv

`astral-sh/setup-uv` v7 or later on riscv64; outside the action, the `uv-riscv64gc-unknown-linux-gnu`
release binary. On riscv64 rows, pass an empty `python-version` to setup-uv when setup-python provides
the interpreter.

## The gotchas, by step

| Step | File |
|---|---|
| Is it worth porting? all-`py3-none` wheels, vendored binaries, conda-blocked dependencies | [feasibility-and-triage.md](references/gotchas/feasibility-and-triage.md) |
| Versions from tags, `setuptools_scm`, sdists | [sdist-source-and-versioning.md](references/gotchas/sdist-source-and-versioning.md) |
| cibuildwheel matrix, abi3, `CIBW_ENVIRONMENT` | [cibuildwheel-matrix-and-abi3.md](references/gotchas/cibuildwheel-matrix-and-abi3.md) |
| Rust, maturin, PyO3 | [rust-maturin-and-pyo3.md](references/gotchas/rust-maturin-and-pyo3.md) |
| Bazel, driving the container | [native-build-bazel-and-drivers.md](references/gotchas/native-build-bazel-and-drivers.md) |
| The manylinux_riscv64 image and its toolchain | [manylinux-image-and-toolchain.md](references/gotchas/manylinux-image-and-toolchain.md) |
| Native dependencies and linking, auditwheel | [native-deps-and-linking.md](references/gotchas/native-deps-and-linking.md) |
| Is the wheel compiled? | [compiled-vs-pure-detection.md](references/gotchas/compiled-vs-pure-detection.md) |
| Dependencies and the RISE index | [dependencies-and-registry.md](references/gotchas/dependencies-and-registry.md) |
| Cython, setuptools, numpy version drift | [build-tool-drift-and-pins.md](references/gotchas/build-tool-drift-and-pins.md) |
| Tests importing the checkout | [testing-and-shadowing.md](references/gotchas/testing-and-shadowing.md) |
| pytest configuration and test selection | [pytest-config-servers-and-selection.md](references/gotchas/pytest-config-servers-and-selection.md) |
| Failures, segfaults, flakes | [test-failures-and-flakes.md](references/gotchas/test-failures-and-flakes.md) |
| Licences of vendored code | [licensing-and-gpl.md](references/gotchas/licensing-and-gpl.md) |
| Validating locally under QEMU | [local-validation-and-rehearsal.md](references/gotchas/local-validation-and-rehearsal.md) |
| PR, CI and maintainers | [pr-ci-and-maintainer.md](references/gotchas/pr-ci-and-maintainer.md) |

The files are large: read the `## In this file` list at the top of one, then the entries you need,
or search them all with `grep -rn '<term>' references/gotchas/`.
