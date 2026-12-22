# Testing riscv64

## Which tests riscv64 runs

The tests the project runs for its other non-x86 architectures, run the same way. A project
that tests aarch64 wheels gets riscv64 wheel tests; one that only builds aarch64 does not get
a riscv64 test job ("If it isn't tested on aarch64, no need to test it on riscv64"). Do not
add end-to-end, sanitizer or benchmark jobs the others do not have.

Upstream projects with no testing of other non-native architectures (abseil-cpp has no s390x,
ppc64le or QEMU job) still need riscv64 testing for code that adds riscv64 paths: in the
validation of the change and in the evidence of the PR, even when that job does not go
upstream.

## Reproduce before you push

Build and test on linux/riscv64 before pushing: in a riscv64 container (QEMU), or on the native
runner. A green local run is a reason to push, not evidence: the evidence is CI on the fork.

- Test what is installed, not the checkout: install the built wheel or binary in a fresh
  environment and run the tests from outside the source tree (`pytest --pyargs`, or a copy of
  the tests in `/tmp`), or the uncompiled package in the checkout shadows the built one.
- Make a test step fail when it should: a `unittest` runner whose result is not checked, or a
  test module without a `__main__` block run as a script, passes while nothing ran. Assert that
  the compiled extension is the one imported.
- Run tests as a non-root user where the suite checks permissions, and with proxy variables
  unset where it talks to localhost.
- Keep build output outside the checkout (`CARGO_TARGET_DIR=/tmp/...`, `--out /tmp/dist`), so
  the tree stays clean for commits.

### In the container

- When the image lacks the project's toolchain (Go, Rust, a JDK, Node, a compiler), install it
  inside the container from the distribution's packages or the project's documented installer,
  and write those commands down with the others.
- Run the build and test jobs the change is about. Never release, publish, deploy, signing or
  credentialed jobs, and never pass a credential, an SSH agent or a token into the container.
- Bound every command with a timeout: a command that hits it failed, it is not missing evidence.
- Keep the failures apart by kind: the image, QEMU, a dependency, the build, the tests.
- Running the project's workflows locally (`act`) is a help for checking a workflow change, never a
  substitute for running the build and test commands directly; a failure of the tool itself says
  nothing about the change.

## Under QEMU

QEMU user-mode is 10 to 15 times slower than native, and some things do not work there.

- Do not run a whole large build under QEMU for local validation: a Rust graph of a few hundred
  crates at `--release` (about 20 minutes for a PyO3 crate, 36 for 145 crates in debug), LTO,
  OpenBLAS or vendored OpenSSL from source, thousands of Fortran files. Validate the parts that
  riscv64 changes (a dev profile, `-O0`, tests off for the packaging check, targeted unit
  tests), and leave the full build to native or cross CI.
- Install build dependencies once and build with `--no-isolation` for repeated local runs; use
  prebuilt riscv64 wheels from PyPI for heavy dependencies (`scipy-openblas32` for BLAS and
  LAPACK).
- `OMP_NUM_THREADS=1` keeps OpenMP code from oversubscribing the emulator.
- ASan and other sanitizers do not run under QEMU user-mode: turn them off there
  (`-DHAVE_SANITIZERS=OFF` and any libatomic variant of the same option) and run them natively.
- Free-threaded CPython builds crash or hang on threaded tests under QEMU, whatever the test
  settings: test them natively.
- Some host-probing code behaves differently under QEMU (a missing binary returns exit 127
  instead of "not found"): gate Windows-only probes on the target OS.
- Stop timed-out containers before retrying: they keep using the CPU.

## Code that dispatches on extensions

Test every path, not only the fastest:

- with the extensions enabled, at VLEN 128 and VLEN 256, so vector code runs at more than one
  vector length;
- with the extensions disabled (a baseline `rv64gc` CPU), so the fallbacks and the
  `riscv_hwprobe` detection run;
- with one extension at a time where the dispatch has a path for it (for example
  `zvbc=false,zbc=true` for a scalar carry-less multiply path).

Select the CPU with `QEMU_CPU`. A sysroot built for `rv64gc` (Debian forky's cross packages, on
an `ubuntu-24.04` host) is needed to run with the extensions off. The native runner's hardware
lacks most of the newer extensions, so it cannot test those paths. Build with both GCC and
Clang where the project supports both, and with CMake and Bazel where it has both.

For performance code, record benchmark numbers (instruction counts under QEMU, cycles on a
model or hardware) against the base, not only test passes. See
[hand-written-code.md](hand-written-code.md).

## A failure on the fork

1. Find whether the job fails the same way upstream (the newest completed run on the base
   branch). If it does, the change did not cause it.
2. Find whether it is transient: see [github-ci.md](github-ci.md#transient-or-deterministic).
3. Otherwise find the cause before changing anything. A tuning change that looks like it fixes
   a flake can hide a real bug: a thread exhaustion on i686 that looked like too much test
   parallelism was a test calling `pool.close()` without `pool.join()`. Fix the cause, and send
   a real bug in the project upstream on its own.
4. Deselecting pathological tests is for local QEMU runs only; CI keeps the project's full
   test command.
5. A failure on a frozen base that upstream has since fixed: bring the upstream fix in, or ask
   to refresh the base, rather than working around it.

## Evidence

What you report is read by reviewers and maintainers who will check it.

- Say what each check was: QEMU container, native runner, or cross build with tests under
  QEMU. Never call a QEMU run native.
- Scope each claim to the rows that ran, with job counts; list what did not run and why (macOS
  skipped on the fork, a job disabled because it fails upstream).
- Link the CI runs of the current head. Upstream, cite runs of the clean series.
- Name checks by what they are (`yaml.safe_load` is not actionlint).
- Verify compiler and intrinsic availability by compiling in the real container before
  answering a reviewer; answers from memory have been wrong.
- When only workflow files changed and the sources match a commit whose CI already passed,
  checking the YAML and the matrix is enough for that change.
