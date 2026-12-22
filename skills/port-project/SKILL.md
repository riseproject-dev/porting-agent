---
name: port-project
description: What the RISE porting work has learnt about adding linux/riscv64 build, test and release support to an upstream project through its own build system and GitHub Actions CI, in any language. Use when planning or writing a riscv64 port, choosing between the shared QEMU path, a cross toolchain and the native ubuntu-24.04-riscv runner, making a fork run the project's CI, shaping the commits and the pull request for upstream, answering maintainers, or triaging a riscv64 build or test failure.
---

# Porting a project to riscv64

This skill collects what the porting work has learnt, from every plan, every attempt
and every review left by the owner of the work and by upstream maintainers. It is
about build systems, CI systems (GitHub Actions only, for now) and everything that makes a
project build, test and release on linux/riscv64. The language-specific parts are under
[`languages/`](languages/).

It is about the project and how riscv64 fits into it, wherever the work is done. How a
particular pipeline or team delivers the work (its branches, its gates, its reports) is
described where that pipeline is, not here.

## The goal

The patch is meant to land upstream and to stay there. A maintainer accepts it when it
reads as the smallest step that puts riscv64 on the same footing as the architectures the
project already supports, and when it costs them nothing they did not already pay for
aarch64. Most of the review comments on development PRs come back to that one point (see
[references/review-feedback.md](references/review-feedback.md)).

## The rules that always hold

1. **Do what aarch64 gets, no more.** Find the nearest existing architecture precedent
   (aarch64, then s390x, ppc64le, loong64) and give riscv64 the same build, the same tests
   and the same release path, in the same place. Tests the project does not run on aarch64
   are not added for riscv64. Steps, variables, venvs or comments that only riscv64 has
   need a reason you can state in the commit message, or they go.
   [references/principles.md](references/principles.md)
2. **Extend what exists, do not add beside it.** Add `riscv64` to the existing
   architecture list, matrix, target list or `case`, in the existing job. A new job, a new
   step or a copy of an existing one needs a technical reason.
3. **Keep the project's topology.** A project that builds its other Linux architectures on
   one x86_64 host through QEMU or a cross toolchain gets riscv64 there too. The native
   `ubuntu-24.04-riscv` runner is for projects that already run one native runner per
   architecture. [references/github-ci.md](references/github-ci.md)
4. **A gap in the riscv64 runner is a bug in the runner, not in the project.**
   `ubuntu-24.04-riscv` should behave like `ubuntu-24.04-arm`. When pipx, a Python, a
   toolcache entry or a tool is missing, use the standard way the other jobs use (for
   Python, `actions/setup-python` with the RISE mirror) or report the gap. Do not add a
   riscv64-only workaround.
5. **One concern per commit.** Version upgrades come first, each in its own commit and
   each with the reason riscv64 needs it. The riscv64 enablement comes last and adds only
   riscv64. Fixups are folded into the commit they fix.
   [references/commits-and-series.md](references/commits-and-series.md)
6. **Leave the project's own files alone.** No changelog, news, README or docs change
   unless the project's history shows that contributors make it. Never edit a generated
   file: change its source (for example `[tool.maturin.generate-ci]` in `pyproject.toml`
   instead of the generated workflow).
7. **Baseline code is `rv64gc`.** Vector or other extensions run only behind runtime
   detection (`riscv_hwprobe`), with an `rv64gc` fallback. No global `-march` with
   extensions and no `-march=native`.
   [references/hand-written-code.md](references/hand-written-code.md)
8. **A failure is a finding.** Diagnose it and fix the cause; a tuning change that makes
   it go away can hide a real bug. [references/testing.md](references/testing.md)
9. **Write for the maintainer.** Say why riscv64 wheels or binaries matter, link the RISE
    context, name what the project has to do (install an app, accept a longer build), and
    offer the alternative before they have to ask.
    [references/upstream-engagement.md](references/upstream-engagement.md)

## How to work

1. **Read the project before you change it.** Its earlier riscv64 work, how its
   maintainers decided, how its build, its tests and its release run, on which runners, for
   which architectures, which workflow publishes, which files are generated and from what,
   and how it wants a contribution shaped.
   [references/research.md](references/research.md),
   [references/contribution-guidelines.md](references/contribution-guidelines.md)
2. **Classify the topology** of each workflow that builds per architecture: a shared host
   with QEMU or cross compilation, or one native runner per architecture. Write down the
   nearest precedent you will follow.
3. **Check every dependency on riscv64**: toolchain, registry artifacts, downloaded
   binaries, base images, actions. See [references/build-systems.md](references/build-systems.md)
   and the language file.
4. **Reproduce on riscv64 before you push**: build and run the tests in a riscv64
   container. A green local run is a reason to push, not evidence for the PR.
5. **Shape the series** as it will go upstream, while you develop: splitting a reviewed
   series later costs another review.
6. **Read the CI of every job**, riscv64 and others, against the upstream run on the base
   branch. A job that fails there too is not caused by the change.
   [references/testing.md](references/testing.md)
7. **Hand over a PR a maintainer can merge**: description with the motivation and the
   links, what it costs them, and the alternative.
   [references/releasing.md](references/releasing.md) covers the release path.

## References

Language-agnostic, one level deep:

| File | Read it when |
|---|---|
| [references/research.md](references/research.md) | Before planning: prior riscv64 work, maintainer decisions, CI and the release path, documentation |
| [references/contribution-guidelines.md](references/contribution-guidelines.md) | Finding how the project wants a contribution: templates, contributing guides, commit conventions, reviewers |
| [references/principles.md](references/principles.md) | Deciding what the change contains, and what it does not |
| [references/build-systems.md](references/build-systems.md) | Adding riscv64 to a build: architecture lists, target triples, autotools, CMake, Meson, Bazel, cross or native, toolchain minimums |
| [references/github-ci.md](references/github-ci.md) | Choosing runners (QEMU, cross, `ubuntu-24.04-riscv`), setting up toolchains, timeouts and build time |
| [references/testing.md](references/testing.md) | Deciding which tests riscv64 runs, triaging a failure or a flake, recording evidence |
| [references/containers.md](references/containers.md) | The project builds or runs in container images: riscv64 manifests, buildx platforms, builder images |
| [references/releasing.md](references/releasing.md) | The change touches a release or publish workflow, a registry, or release artifacts |
| [references/commits-and-series.md](references/commits-and-series.md) | Splitting and ordering commits, writing their messages |
| [references/upstream-engagement.md](references/upstream-engagement.md) | Writing the PR description, answering maintainers, handling a refusal |
| [references/hand-written-code.md](references/hand-written-code.md) | The change adds or touches assembly, intrinsics, SIMD or RVV code |
| [references/review-feedback.md](references/review-feedback.md) | The evidence: what reviewers asked for, by category, with counts and examples |

By language:

| Language | File |
|---|---|
| Python (wheels: cibuildwheel, manylinux, maturin, setuptools-rust, the RISE index) | [languages/python/GUIDE.md](languages/python/GUIDE.md) |
| Rust | [languages/rust.md](languages/rust.md) |
| Go | [languages/go.md](languages/go.md) |
| C and C++ | [languages/c-cpp.md](languages/c-cpp.md) |
| Java and the JVM | [languages/java.md](languages/java.md) |
| JavaScript and Node.js | [languages/javascript.md](languages/javascript.md) |

A project often has several: a Python package with a Rust or C++ core reads the Python
guide and the file of its native language.

## Keeping this skill current

When a port teaches something that the next port in another project can use, add it to
the reference file or language file it belongs to, as a rule, the failure it prevents and
the contribution it comes from. Remove what turns out to be wrong. Describe how things
are, not plans.
