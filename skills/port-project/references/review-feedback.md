# What reviewers asked for

The evidence behind the rules of this skill: every comment, review and inline comment that
a human left on the development PRs and upstream PRs of the porting work, sorted into
categories. As of December 2026: 277 development PRs (64 with human comments) and 79
upstream PRs (29 with human comments), 201 items without bots and duplicates. 92 items
are from the owner of the porting work on development PRs, 10 from a RISC-V performance
reviewer on one development PR (abseil-cpp), and 51 from upstream maintainers. Each item
is counted once, in its main category.

## The owner, on development PRs (92)

| Category | Items | Rule |
|---|---:|---|
| Unexplained or unneeded change | 26 | [principles.md](principles.md#every-line-needs-a-reason) |
| riscv64 singled out | 15 | [principles.md](principles.md#do-what-aarch64-gets) |
| Workaround for a runner gap | 14 | [github-ci.md](github-ci.md#a-runner-gap-is-a-runner-bug) |
| Fork CI mechanics (`{debug}`) | 13 | [fork-validation.md](fork-validation.md) |
| New job or step instead of the existing one | 9 | [principles.md](principles.md#extend-what-exists) |
| Commit structure | 6 | [commits-and-series.md](commits-and-series.md) |
| Changelog, README or docs touched | 3 | [principles.md](principles.md#leave-the-projects-own-files-alone) |
| CI failure diagnosis | 3 | [testing.md](testing.md) |
| Platform detail | 3 | [build-systems.md](build-systems.md) |

### Unexplained or unneeded change (26)

The largest category. The worker added steps, variables, venvs, pins or comments that
nothing required, and did not say why.

- The same comment on 11 cmake-wheel repositories, each on the `release.yml` change:
  "is this really necessary?"
- jianlins/quicksectx, six comments on one PR: "That makes no sense, remove that change.",
  "This line is unnecessary, remove it.", "Same."
- kevinheavey/based58: "Why this change? Describe it in the commit description if it's
  really necessary." and "And why is the venv even necessary?"
- adobe-type-tools/cffsubr: "You don't need that, `3.12` works out of the box."
- cmake-wheel/cmeel-glpk: "Add a short comment explaining why and what it's doing."
- zopefoundation/extensionclass: "What's the case where it's a Debian-based distribution?"

### riscv64 singled out (15)

Tests, steps or special cases that riscv64 had and the other architectures did not, and
the reverse: riscv64 left out of what the others do.

- pyca/bcrypt: "If it isn't tested on aarch64, no need to test it on riscv64", then "I
  want to remove all changes to `.github/workflows/ci.yml` entirely."
- cvxopt/cvxopt: "upstream doesn't build and test on aarch64, it doesn't stop them from
  releasing."
- scoder/acora: "Remove that block, no other platforms do testing, there is no reason for
  riscv64 to be singled-out like that."
- linka-cloud/d2vm: "It's not tested e2e on arm64 so no need to add riscv64."
- delta-io/delta-sharing: "Remove this testing, no other platform do it."
- codyray/pycronexpr: "Remove that test, it didn't exist before."
- cheetahtemplate3/cheetah3: "Why are you adding this variable specific to `riscv64`?"
- The reverse: dulwich "Don't exclude riscv64 on PRs"; stranger6667/css-inline "It
  shouldn't hurt to do that on every platforms?"; quicksectx "Why not upgrading all
  platforms to `4.3.0`?"; chia-network/chiavdf "Why not downloading ... just the same as
  the other platforms?"; apache/tvm-ffi "Why can't we use the same steps on `riscv64`?"

### Workaround for a runner gap (14)

The worker worked around something `ubuntu-24.04-riscv` lacked, or seemed to lack, instead
of using the standard way or reporting the gap.

- cmake-wheel (three repositories): "pipx should work on `ubuntu-24.04-riscv` now"; two
  more: "why not using `pipx install cibuildwheel`?"
- everruns/bashkit: "`ubuntu-24.04-riscv` _should_ behave just like `ubuntu-24.04-arm` or
  `ubuntu-24.04`, any discrepancy is a bug."
- aiortc/pylsqpack: "Can't it use https://github.com/riseproject-dev/python-versions with
  https://github.com/actions/setup-python/pull/1302 ?"; moderngl/glcontext: "Why can't you
  use `actions/setup-python`?"; psf/black: "Isn't 3.15 already on the riscv64 runner?"
- apache/tvm-ffi: "Fixed with riseproject-dev/python-wheels#5298, remove it."
- chia-network/chiabip158: fixed in the pipeline instead (riseproject-dev/porting-agent#641).
- pyca/infra: "Why not updating the pyca/static-nodejs directly and make it available on
  riscv64?"
- baseplate-admin/resvg-py: an upstream commit fixes the CI failure; bring it in instead
  of working around it.

### Fork CI mechanics (13)

- Five PRs: "Disable the macos runners in a `{debug}` commit" (sagemath/cysignals,
  google/brotli-wheels, aio-libs/aiokafka, baseplate-admin/resvg-py,
  sagemath/memory_allocator).
- fornwall/advent-of-code and scoder/acora: "You'll need to add `on: pull_request:` for CI
  to run".
- movermeyer/backports.datetime_fromisoformat: `publish.yml` is disabled on the fork, so
  its `{debug}` changes never run; add a `{debug}` workflow on `pull_request` that builds
  and tests riscv64 with the same settings.
- msclock/cppcheck-wheel, mosquito/cysystemd, docling-project/docling-nlp: a `{debug}`
  commit that lowers write permissions, so the fork runs the workflow.
- kevinheavey/based58: disable `lint` and `nox`, which fail upstream for reasons unrelated
  to riscv64 (retired `actions/cache@v2`, Python 3.7 no longer on the runner).
- abseil/abseil-cpp: "CI on this PR does not exercise riscv64 at all"; add QEMU testing
  with explicit `QEMU_CPU` profiles, in a `{debug}` commit, because upstream tests no
  other non-native architecture.

### New job or step instead of the existing one (9)

- apache/arrow-adbc: "Why is that a whole new job? Why isn't it integrated to ..."
- k0lb3/astc-encoder-py: "`joerick/cibuildwheel` _is_ `pypa/cibuildwheel`. Simply update
  this line ... and integrate `riscv64` instead of adding another step."
- pyyoshi/cchardet: "Merge into `build-wheels`, you can use a matrix for each version".
- pyca/bcrypt, jianlins/quicksectx, chia-network/chia_rs: integrate into the existing job.
- dbt-labs/dbt-extractor: add `riscv64` to `target: [aarch64, armv7, s390x, ppc64le, ppc64]`.
- cheetahtemplate3/cheetah3: put the step after the aarch64 one.
- linka-cloud/d2vm: give `linux/riscv64` its own `case` branch, like the others.

### Commit structure (6)

- datamade/affinegap: "break down the commit ... into bits and pieces that have to do with
  versions updates first, and riscv64 last." It also may not disable Coveralls without
  explanation.
- kevinheavey/based58, 124C41p/betterproto-rust-codec: split the riscv64 enablement from
  the version bumps.
- zopefoundation/extensionclass: amend the fixup into the commit it fixes.
- pwndbg/capstone6pwndbg: "we are not changing their entire workflow just for riscv64
  unless they explicitly ask for it."
- aliyun/aliyun-log-python-fastpb: "This change should not be in a `{debug}` commit if we
  want to have a chance for the land to be tested and land upstream".

### Changelog, README or docs touched (3)

zopefoundation/extensionclass (`CHANGES.rst`: "Drop that unless it's a necessary
requirements in the contributing guidelines"), pycompression/python-zlib-ng
(`CHANGELOG.rst`), linka-cloud/d2vm (`README.md`: "too much unnecessary information").

### CI failure diagnosis and platform details (6)

- python-lz4/python-lz4: an i686 thread exhaustion first blamed on `--parallel-threads`,
  then found to be a test that calls `pool.close()` without `pool.join()`: diagnose before
  you tune.
- gmpy2/gmpy2: the fork had no tags, so `setuptools_scm` built `0.1.dev`.
- linka-cloud/d2vm (goreleaser must exclude windows and macOS on riscv64),
  jianlins/quicksectx (`-mtune=generic` only where the compiler accepts it),
  pschanely/crosshair (add `PIP_EXTRA_INDEX_URL` and `PIP_PREFER_BINARY`).

## The performance reviewer, on abseil-cpp (10)

The one deep code review of hand-written RISC-V code. In order:

- Evidence first: "why are the checks failing?", "Did you build and run the patched
  version somewhere, e.g. with QEMU? Did you record any results?"
- Design: "why make a new case instead of expanding TryNewCRC32AcceleratedX86ARMCombined()?"
- Three rounds of QEMU instruction counts and gem5 cycles: a Zbb `Group::Match` that
  regressed `raw_hash_set`; inline assembly where intrinsics compile to the same
  instruction ("How come you use gcc 13?"); per-file `-march` copts that downgrade a richer
  baseline; a CRC32C vector kernel that does not scale with VLEN; `vsetivli` before nearly
  every vector instruction when element widths are mixed; a base 26 commits behind; "Check
  the disassembly of the hot paths".
- A reversal: the orc.b `Match` was better after all; GCC 15 and 16 model the builtin as a
  call that may write memory, so inline assembly is right under GCC up to 16.
- The series: one commit per feature, every fixup folded in, rebased, commit messages in
  the project's style naming extensions, toolchain minimums and how it was tested, and the
  old head kept on a branch before the force-push.

See [hand-written-code.md](hand-written-code.md).

## Upstream maintainers (51)

Of the 79 upstream PRs: 11 merged, 6 closed without merging, 62 open.

| Category | Items | Rule |
|---|---:|---|
| The runner app and third-party infrastructure | 12 | [github-ci.md](github-ci.md#the-native-runner) |
| "Why? Who needs this?" | 11 | [upstream-engagement.md](upstream-engagement.md#say-why) |
| Matrix and scope precision | 10 | [principles.md](principles.md) |
| Project conventions and process | 7 | [upstream-engagement.md](upstream-engagement.md#follow-the-projects-process) |
| Approvals and merges | 5 | |
| CI time and cost | 4 | [github-ci.md](github-ci.md#build-time-and-timeouts) |
| Fix it in shared tooling | 2 | [upstream-engagement.md](upstream-engagement.md#fix-shared-tooling) |
| Communication quality | 1 | [upstream-engagement.md](upstream-engagement.md#answer-like-a-person) |

### The runner app and third-party infrastructure (12)

- long2ice/asyncmy: "it relies on a third-party runner service that requires installing an
  external GitHub App on this repository, introduces external runner availability as a
  blocker for the PyPI `upload` job, and puts a third-party build environment in the
  release wheel publishing path." Asked for QEMU on `ubuntu-latest`; merged that.
- Legrandin/pycryptodome: the personal-account app "requires 'Read and write access to
  administration': that is way too broad and not acceptable." Switched to QEMU.
- moderngl/glcontext: "Installing an app is too complicated for us. It also doesn't work
  for forks. Build time doesn't matter to us." The maintainer switched to QEMU.
- closeio/ciso8601: "Are there reasons we can't run the RISC-V builds through QEMU?" Done
  by the maintainer in their own PR.
- G-Research/ahocorasick_rs: "Doesn't seem like there are many risc v runners?" (the app was
  not installed); beancount/beancount: "If you could tell me this github runner ...".
- aiortc/pylsqpack, rogerbinns/apsw: is there an Ubuntu 26.04 riscv64 image yet?
- Installed by the maintainers: sagemath/cysignals (after asking on their chat),
  everruns/bashkit, aiortc/pylsqpack, gmpy2/gmpy2.

### "Why? Who needs this?" (11)

The most common reason a PR is closed. The question is about the project's cost and its
users, not about the code.

- basetenlabs/truss: contributions only from users of the project, per policy. Closed.
- mongodb/mongo-python-driver: "our team doesn't have the capacity nor the speciality to
  uphold a commitment to riscv64 support ... Are you currently using riscv64?" Closed.
- agronholm/cbor2: "why did you ask for me to use CPU cycles (it's a nontrivial amount) to
  build wheels? I recently received a request for armv7, ppc64le and s390x wheels because
  someone actually needed them." Closed.
- scoder/acora: "I'd rather archive the project than add more wheels for it."
- marcelm/dnaio: "I suggest to include some kind of motivation in the PR description."
  After finding the RISE blog post and the dashboard on their own: "it would have been
  nice to have these links in the PR description already." Then positive.
- marcelm/dnaio (second maintainer): "distros always come with a C-compiler. So pip install
  would always work from the source distribution."
- baseplate-admin/resvg-py: "Did you test the riscv64 for your use-case?"

### Matrix and scope precision (10)

- sagemath/cysignals: apply the timeout change only when `matrix.os ==
  'ubuntu-24.04-riscv'`, "otherwise this could hide performance bugs", with a cleaner
  expression for it.
- baseplate-admin/resvg-py: riscv64 has no musllinux wheels, so the docs row is wrong; and
  PyPy builds moved to another job, which needs riscv64 too.
- gmpy2/gmpy2: comment the extra index with the upstream issue it waits for; drop musllinux
  on riscv64; try GMP's generic `--disable-assembly` build.
- openai/tiktoken: check that every expected riscv64 wheel is in the merged artifact.
- sagemath/memory_allocator: questions on a removed dependency.

### Project conventions and process (7)

124C41p/betterproto-rust-codec ("you're modifying an auto-generated file. Please modify
`pyproject.toml` instead"), linka-cloud/d2vm (sign your commit), igraph/python-igraph
(check the box of the PR template), ansible/pylibssh ("The commit SHA in the file name is
fake. You must've force-pushed"), marcelm/dnaio (the action version is not current),
everruns/bashkit (pin the mirror to a commit SHA in a release workflow), and a CLA the
contributor could not sign (aliyun/aliyun-log-python-fastpb, closed).

### CI time and cost (4)

ansible/pylibssh ("60 is way too much. My strategy's been adding like 30% on top of the
normal time", and measure whether an arm or an x86 host builds the image faster),
gmpy2/gmpy2 ("it looks *too* slow"), with build time also raised on marcelm/dnaio (30
minutes under QEMU instead of 2) and agronholm/cbor2.

### Fix it in shared tooling (2)

sagemath/cysignals ("maybe consider upstreaming a patch to `cibuildwheel`"),
rogerbinns/apsw ("I strongly recommend you get cibuildwheel updated").

### Communication quality (1)

ansible/pylibssh: "as the agentic context guardrails say, we expect bidirectional comms in
reviews, not slop." One item, but it names the risk every reply carries.
