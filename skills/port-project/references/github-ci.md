# GitHub Actions for riscv64

## Choose the path the project already uses

A project builds its non-x86 Linux targets in one of three ways. Find which one, and give
riscv64 the same:

| The project builds aarch64 (or s390x, ppc64le) | riscv64 gets |
|---|---|
| On one x86_64 host through QEMU (`docker/setup-qemu-action`, `CIBW_ARCHS_LINUX`, `uraimo/run-on-arch-action`, buildx `platforms`) | the same job, `riscv64` added to the same list |
| On one x86_64 host with a cross toolchain (maturin-action cross containers, `GOARCH`, a cross gcc, Zig) | the same job, the riscv64 target added |
| On one native runner per architecture (`ubuntu-24.04-arm`, `windows-11-arm`) | a `ubuntu-24.04-riscv` row |

Classify each workflow that builds per architecture before choosing: one shared host whose job
lists the architectures (QEMU or cross), or one runner row per architecture. In a shared-host
topology, add riscv64 to the same list and keep the shared runner: do not introduce
`ubuntu-24.04-riscv`, runner-specific expressions or riscv64-only QEMU exclusions there. Follow
the nearest precedent rather than preferring the RISE runners.

Depart from the precedent only with technical evidence that its path cannot work for
riscv64, and say so in the commit message. Cases seen:

- Free-threaded CPython (`cp313t`, `cp314t`) crashes or hangs on threaded tests under QEMU
  user-mode, whatever the test settings: those wheels need native riscv64.
- Heavy optimized builds (Rust release builds of large crate graphs, LLVM at `-O3`, mypyc,
  more than 15 wheels of `-O3` Cython) do not fit the job limit under QEMU: cross compile,
  shard, or use the native runner.
- ASan does not run under QEMU user-mode: sanitizer tests run on the native runner.

When the choice is not settled by the evidence (a maintainer asks for QEMU, a project
without any per-architecture precedent), ask the human who owns the work.

## The native runner

`ubuntu-24.04-riscv` is a runner of the RISC-V GitHub Runners service
(https://ci.riseproject.dev/), on real RISC-V boards. It is not GitHub-hosted: say so.

- **It needs a GitHub App installed by the upstream owner.** For an organization, the RISE
  RISC-V Runners app asks only for "Self-hosted runners: read and write". For a personal
  account, the app asks for "Administration: read and write", which some maintainers refuse
  as too broad. Until the app is installed, jobs on `ubuntu-24.04-riscv` stay queued and are
  cancelled after 24 hours. Say this in the PR description, with the install link, before a
  maintainer finds a queued job (see [upstream-engagement.md](upstream-engagement.md)).
- **Some maintainers will not accept a third-party runner**, least of all in the workflow
  that publishes releases ("puts a third-party build environment in the release wheel
  publishing path"). Offer QEMU on a GitHub-hosted runner as the alternative, up front.
- **Labels.** `ubuntu-24.04-riscv` is generally available. `ubuntu-26.04-riscv` exists in
  early access only: it needs RVA23 hardware, which is not yet available in volume. Use the
  GA label unless the owner of the work says otherwise. Ubuntu 26.04 on riscv64 is RVA23, so
  binaries built there do not run on RVA20/RVA22 hardware.
- **The cores are slow.** A test suite that takes 24 s on `ubuntu-24.04-arm` took 210 s there.
  Plan for about 10 minutes per compiled wheel.
- **The commit that adds or relies on it** mentions `RISC-V GitHub Runners [1]` in its body
  and ends with the line `[1]: https://ci.riseproject.dev/`.

### What it has

Read `riseproject-dev/riscv-runner` (`Dockerfile.ubuntu`) for the current image rather than
inferring from a container. As observed:

- CPython 3.10 (or 3.11) to 3.15 in the toolcache (`/opt/hostedtoolcache/Python/*/riscv64`),
  system Python 3.12.3 with `python3-pip` and `python3-venv`, and `pipx` (in
  `/usr/local/bin`).
- Its pip is 24.0, which does not recognize `manylinux_2_31_riscv64` or newer tags: upgrade
  pip in its own step before installing wheels (see the Python guide).
- `apt-get` does not assume yes as GitHub-hosted runners do: pass `-y`.
- No static riscv64 Node.js is published, so JavaScript actions that run inside a riscv64
  container need care (see [containers.md](containers.md#javascript-actions-in-a-riscv64-container)).

## A runner gap is a runner bug

`ubuntu-24.04-riscv` is meant to behave like `ubuntu-24.04-arm`. When something the other
jobs use seems missing, check before you work around it, and use the same mechanism as the
other jobs:

- **Python:** `actions/setup-python`, the way the other jobs of the workflow do; never apt,
  deadsnakes, pyenv, `uv python install`, a container, a hard-coded `/opt/python-3.12/bin`, or a
  venv to stand in for it. See [Python on the runner](#python-on-the-runner).
- **pipx:** it is installed; keep the project's `pipx install ...` steps.
- **uv:** `astral-sh/setup-uv` v7 or newer supports riscv64; older versions do not. Outside
  the action, install the prebuilt `uv-riscv64gc-unknown-linux-gnu` release binary instead of
  `pip install uv`, which builds it from source.
- **A tool the project downloads as a prebuilt binary** (a static Node.js, a linter, a
  protoc): look for its riscv64 build upstream of the tool, or fix it there (pyca once
  needed a riscv64 static Node.js in its own builder images), rather than building it in
  the project's workflow.
- When the runner truly lacks something, report it to the runner maintainers and to the
  owner of the work; a fix in the runner image is the fix (the missing `_zstd` module of an
  early CPython toolcache build, the missing pipx of an early image).

### Python on the runner

1. **When the requested version is in the toolcache** and `check-latest` is false, any recent
   `actions/setup-python` resolves it locally: change nothing. The toolcache has CPython 3.10 (or
   3.11) to 3.15; read the runner image for the exact list.
2. **Otherwise use the RISE mirror.** setup-python's default source, `actions/python-versions`,
   has no riscv64 builds. `https://github.com/riseproject-dev/python-versions` publishes CPython
   for `linux/riscv64` (3.10 onward, the `a`, `b` and `rc` prereleases, and the free-threaded
   builds from 3.13) in the same tarball layout, with a `versions-manifest.json` of the same
   schema at the root of its `main` branch: read it for the versions it has. Point setup-python
   at it with the `mirror` input, which `actions/setup-python` has from v7.1.0
   (https://github.com/actions/setup-python/pull/1302); an older pin is a version upgrade in a
   commit of its own. Set no `mirror-token`: the manifest is public on a GitHub host and the
   default `token` reads it.
3. **Set `mirror` on the riscv64 rows only:** the manifest lists no other architecture, and an
   empty `mirror` falls back to the default source. A riscv64 job of its own:

   ```yaml
   - uses: actions/setup-python@v7.1.0
     with:
       python-version: "3.13"
       mirror: https://raw.githubusercontent.com/riseproject-dev/python-versions/main
   ```

   In a matrix shared with other runners, keep the one setup-python step and give `mirror` an
   expression on the runner of the row: the URL above for `ubuntu-24.04-riscv`, the empty string
   otherwise.
4. Keep the project's way of pinning the action (a tag, or a full commit SHA with a version
   comment), and its `python-version` and `allow-prereleases` inputs.
5. PyPy and GraalPy ignore `mirror` and have no riscv64 builds: leave them out of the riscv64 rows.
6. A project's own wrapper action that has no `mirror` input (some fall back to pyenv) is the one
   case where the riscv64 step differs from the others.

`actions/setup-python` and `astral-sh/setup-uv` provide Python differently (the toolcache, or
uv's own downloads); note which one each workflow uses before changing it.

## QEMU

- Register binfmt with `docker/setup-qemu-action` (v4, the current major, is v4.4.0), with
  `platforms: riscv64` or the project's existing list. Add it to the riscv64 leg only when
  the others do not need it.
- Under QEMU, builds are about 10 to 15 times slower: dnaio took 30 minutes instead of 2,
  pylibssh's image build 34 minutes. Large builds need `-O0` or a dev profile for local
  validation, `-j` limited by memory (`-j2` for heavy C++20), and `-g0` for huge translation
  units.
- For code that dispatches on extensions, set the CPU explicitly with `QEMU_CPU` (for example
  `rv64,v=true,vlen=128,zba=true,zbb=true,zbc=true,zbs=true,zvbc=true,zvkned=true`), at more
  than one VLEN, and once with the extensions off (see [testing.md](testing.md)). The native
  runner's hardware lacks most of the newer extensions, so it cannot test those paths.

## Cross toolchains

- Rust: the target is `riscv64gc-unknown-linux-gnu`. maturin-action cross-compiles riscv64
  in `ghcr.io/rust-cross/manylinux_2_31-cross:riscv64` on x86_64 when `manylinux` is `2_31`
  or `auto`; `2_39` selects the native `quay.io/pypa/manylinux_2_39_riscv64` image, which
  needs QEMU. See [../languages/rust.md](../languages/rust.md).
- C and C++ with tests under QEMU: a `debian:forky` container on `ubuntu-24.04` has an
  rv64gc-baseline sysroot, GCC 16, Clang 21 and QEMU 11 with `riscv_hwprobe` support. See
  [../languages/c-cpp.md](../languages/c-cpp.md).
- Go cross compiles natively: `GOARCH=riscv64`. See [../languages/go.md](../languages/go.md).

## Workflow mechanics that bite

- **`matrix.include` merges.** An `include` entry whose keys match an existing combination
  is merged into it instead of adding a job: `{os: ubuntu-latest, arch: riscv64}` can turn
  the x86_64 job into a riscv64 one. Add riscv64 as an entry that matches no existing
  combination, or through the axis the others use.
- **`''` is false in expressions.** `cond && '' || 'x'` is always `'x'`. Invert it:
  `matrix.os != 'ubuntu-24.04-riscv' && 'x' || ''`.
- **A step that differs for riscv64** is clearer as two steps with opposite `if:` than as a
  shell conditional, and keeps the other rows byte for byte as upstream has them. Prefer one
  shared step with a conditional input when only an input differs.
- **Artifact names must be unique** per matrix row with `upload-artifact` v4 and later.
  Check that the publish job's download pattern (`pattern: wheels-*`) matches the new name.
- **`fail-fast`** cancels the riscv64 leg when an unrelated leg fails, and the reverse: a
  cancelled riscv64 leg is no result.
- **Action refs.** Check that a ref exists before using it: `pypa/cibuildwheel` publishes only
  exact tags (`v4.4.0`), never `v4`. Keep the project's way of pinning (a tag, or a full SHA
  with a version comment). In a release workflow, pin a third-party URL (a mirror) to a
  commit when the project pins.
- **Removing a runner from a matrix** means removing its `include` and `exclude` entries too.
- **Custom runners.** Note which runner labels are not GitHub-hosted (self-hosted, larger,
  third-party labels such as `ubuntu-24.04-riscv`): a contributor's fork, and some
  organizations, cannot use them.
- **Job names** that interpolate a matrix value that becomes an object show `Object`: name
  the key.
- **Workflow files with CRLF line endings** must keep them.
- **Policy that looks like a bug** (`max-parallel: 2`, a concurrency group) is left alone.

## `ubuntu-latest` is Ubuntu 26.04

Since `ubuntu-latest` moved to 26.04, these fail for reasons unrelated to riscv64:

- no Python 3.8 or 3.9 from setup-python;
- Docker 29.4.2's seccomp profile denies `socketcall(2)` to 32-bit i686 glibc containers
  (`manylinux2014_i686`): DNS fails in a few milliseconds, every time.

They are deterministic: a rerun does not help. Pinning the affected job to `ubuntu-24.04` is
needed upstream too: when it blocks the port, it is a commit of its own, before the riscv64
commit.

## Build time and timeouts

- GitHub stops a job at 6 hours. Native riscv64 wheel jobs take about 10 minutes per compiled
  wheel; manylinux and musllinux built in sequence in one job double that.
- Set `timeout-minutes` from a measured run plus about 30 percent, as maintainers do, not a
  round large number. Scope a longer timeout to the riscv64 row
  (`${{ matrix.os == 'ubuntu-24.04-riscv' && 120 || 45 }}`).
- When a job does not fit, split it the way the project's matrix already splits (manylinux
  and musllinux as separate jobs, a few wheels per job), without hard-coding a Python list
  the project derives elsewhere.
- Build time is a cost for the maintainer: say it in the PR (see
  [upstream-engagement.md](upstream-engagement.md)).

## Transient or deterministic

Rerun only the failed jobs, and change nothing, for: a runner that disconnected (a step stuck
`in_progress`, no "Complete job", a 404 on the log), no disk space, `auth.docker.io` 429, an
image pull `unexpected EOF`, a registry download failure, a hang on one cell while the siblings
pass, a cross build that passed on an earlier attempt of the same commit.

Never rerun unchanged: a fork without tags, a missing secret, a retired runner, a toolchain
version drift on `ubuntu-latest`, a failure that also happens on upstream's base branch. A job
that hits its timeout far above its normal duration is transient; one whose normal duration is
near the limit needs a longer limit or a split.
