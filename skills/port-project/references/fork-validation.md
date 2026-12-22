# Making the project's CI run on the fork

The series is developed on a fork (`riseproject-upstreaming/<repo>`, branch `riscv64-dev`)
and validated by the project's own workflows on a pull request inside the fork. A fork is
not the upstream repository: it has no secrets, no environments, no self-hosted runners, no
tags unless they were copied, and GitHub gives it fewer runners. Some workflows the pipeline
disables on the fork because they could write to it. A `{debug}` commit is how the series
makes CI run there without changing what goes upstream.

## What a `{debug}` commit is

- Its subject starts with `{debug}`. The submission drops every `{debug}` commit, so it
  never goes upstream.
- It changes only `.github/workflows/*` files. Anything else (a build file, a script, a
  test) is part of the series or nothing: the clean head without the `{debug}` commits must
  differ from the tested head by workflow files alone, so the fork's CI counts for it.
- It enables validation only, never publication and never a secret.
- One concern per `{debug}` commit (macOS runners, a trigger, a permission, a job that fails
  upstream), placed after every non-debug commit, so each one can be audited and dropped
  cleanly. Merge related runner disables into one commit.
- Anything that must land upstream is never a `{debug}` commit. Pinning a job to
  `ubuntu-24.04` because `ubuntu-latest` broke it is needed upstream too: it is a commit of
  the series, before the riscv64 commit.

## Before you push: classify every failing job

Read the newest completed run of each workflow upstream against the base branch, and sort
each failing job of the fork run into:

1. caused by the series: fix it in the series;
2. no runner on the fork (`no_runner`, `unsupported_runner`): `{debug}`, below;
3. fails the same way upstream, at the same step: `{debug}`, below;
4. never runs upstream (its `if:` holds only on a fork): `{debug}`, below;
5. transient (an image pull `unexpected EOF`, a runner with no disk, a hang while the
   sibling cells pass): rerun the failed jobs, change nothing;
6. none of these: diagnose, or ask a human.

Push the `{debug}` commits for every class at once. A partial fix (macOS only, while a
second deterministic failure remains) cannot make CI green and costs a full cycle.

## The cases

### macOS and other runners the fork does not get

GitHub-hosted macOS jobs (`macos-latest`, `macos-15`, `macos-15-intel`, `macos-26`) are
routinely cancelled on the fork with no runner. This is the most frequent fork fix, in more
than 60 contributions.

- Remove every `macos-*` entry of every matrix that lists one, in every workflow that runs,
  in one `{debug}` commit. Disabling only the one that was cancelled leaves the next workflow
  to cancel on the next run.
- Remove the matching `include` and `exclude` entries too: a dangling `include` makes GitHub
  synthesize a job anyway, and stale entries trip actionlint.
- When a build matrix feeds a test or check matrix (`wheel` into `test-wheel`, a checker
  script that lists the expected platforms), remove macOS from both, or the consumer fails
  on a missing artifact.
- A standalone job gets `if: false`.
- Self-hosted runners of the upstream organization (`self-hosted`, larger runners, private
  ARM64 pools) never get a job on the fork; they queue for 24 hours. Remove them the same
  way.

### Jobs that are skipped and jobs that depend on them

`if: false` skips the job, and GitHub skips every job that `needs:` it.

- When the dependent job is a check you want to run, remove the disabled job from its
  `needs:` too.
- Aggregators such as `re-actors/alls-green` with `allowed-skips: []` fail on a skipped job:
  list it in `allowed-skips` or remove it from `needs:`.
- Pick the mechanism the project's linters accept: some run actionlint that rejects a
  constant `if: false` (use a guard such as `github.repository == '<upstream>'` instead),
  some run zizmor that warns on skipped jobs (delete the job in the `{debug}` commit).

### Workflows that never run on a pull request

Release-only workflows (on a tag, a release, a push to `main`, `workflow_dispatch` only) hold
the riscv64 build in many projects and never run on the fork's pull request.

- When the existing workflow already has a `pull_request` trigger covering the base, add
  nothing.
- Otherwise add `pull_request` (or lift the tag or `github.ref` guard) in a `{debug}`
  commit, and gate every publish, upload and version-from-tag step to the release event
  (`if: github.event_name == 'release'`, or `!= 'pull_request'`), so the PR run builds and
  tests without publishing.
- Or add a small read-only `{debug}` workflow on `pull_request` that builds and tests
  riscv64 with exactly the settings of the release workflow. This is the way when the
  release workflow is one the fork disables (`id-token: write`, PyPI environments), since
  `{debug}` changes to a disabled workflow never run.
- When the release workflow builds riscv64 but tests nothing (no `test-command`), a
  `{debug}` commit can add `CIBW_TEST_REQUIRES`/`CIBW_TEST_COMMAND` to the riscv64 row, so
  the fork proves the wheels import and pass, without changing the upstream commit.
- When lifting a `workflow_dispatch` guard, check that the rows it enables do not use
  runners GitHub retired: they fail for reasons that have nothing to do with riscv64.
- A release workflow that publishes can have its publisher stubbed on the fork (a `twine`
  on `PATH` that only lists the files) so the PR exercises the whole path without
  uploading.

### Write permissions

The pipeline disables a whole workflow on the fork, riscv64 jobs included, when
`pull_request` can start a job with a write permission other than `id-token` (for example
`contents: write`, its own or the workflow default). An `if:` on a step is no gate.

- In a `{debug}` commit, lower such jobs to `contents: read` (with their release steps gated
  to the release event), or disable a job that only aggregates or auto-approves (for example
  a `pass` job that writes `pull-requests`).
- A job that calls a reusable workflow counts with its own `permissions`: lower them in the
  caller and in every job of the called workflow, since GitHub refuses a called job that
  asks for more than its caller grants.
- Never touch `id-token: write` or the publisher steps: publication fails out of the box
  for the fork identity, and that is intended.

### Jobs that already fail upstream

A job that fails the same way in the newest upstream run on the base branch (a retired
action such as `actions/cache@v2`, a Python the runner no longer offers, a lint a newer
toolchain made stricter, an Android job on a JDK its Gradle does not support) gets a
`{debug}` commit that disables only that job, naming the job and the upstream run in its
message.

- Never disable a job that passes upstream: rerun it, or it hides a real problem.
- When upstream has no retained run to prove it (retired runners, workflows
  `disabled_manually`, no recent runs), ask the human before disabling it.
- Jobs that need secrets or private infrastructure (cloud registries, remote build
  execution, larger runners) cannot pass on the fork: ask the human, who can authorize
  swapping them to public runners or skipping them on the fork.
- Never disable a job the series adds or changes, and never a riscv64 job.

### Jobs that only run on forks

A workflow gated on `github.event.pull_request.head.repo.fork == true` or on
`github.repository != '<upstream>'` runs on the fork and never upstream. Read the upstream
runs: when it is always skipped there, give it `if: false` in a `{debug}` commit instead of
repairing code nobody runs.

### Missing tags

A fork created with only the default branch has no tags. Version-from-tag tools
(`setuptools_scm`, `git describe`, a `check-version` job) then build `0.1.dev0` or fail.
Create the fork with the upstream tags. Where the tag is still missing, a `{debug}` step that
creates the needed tag locally at the right ancestor is deterministic and needs no network.
A change to `pyproject.toml` to set a static version is not a fix: it is outside the
workflows, so the clean head would need its own CI.

### Signed commits and other identity checks

Upstream checks that require signed commits (`check-commit-signing.yml`), a PR title
pattern, a label, or a CLA cannot be met by an unsigned bot commit on the fork. Push through
a path that signs, or skip the check on the fork in its own `{debug}` commit with the owner's
approval. A commit-message linter that rejects the `{debug}` prefix is skipped the same way.

### Other differences of a fresh fork

- `fail-fast` cancels the riscv64 leg when an unrelated leg fails: `fail-fast: false` in a
  `{debug}` commit keeps the evidence.
- A fresh fork has a cold `actions/cache`, which can expose a dependency upstream hides behind a
  warm cache (a tool a cached step never installs). Provide it in a `{debug}` commit; do not skip
  the tests.
- A workflow GitHub disabled on the fork and that was enabled again can still skip every job
  through a job-level `if:` that excludes same-repository pull requests: adjust that guard too.
  Workflows GitHub reports as `disabled_manually` never run: ask the human.
- When the frozen base fails a check that upstream has fixed since (a security audit, a pinned
  tool), a newer base is the fix: ask for it rather than working around the old one.
- Label events (`labeled`, `unlabeled`) can rerun the whole matrix on the fork for nothing.

## What a fork run proves

- Link only runs on the current head, and only runs of the clean series when you cite them
  upstream: a run that only a `{debug}` commit made possible is evidence for the
  development PR, not for the maintainers.
- Check workflow runs, not only the PR's check runs: a workflow with a YAML error fails with
  zero jobs and never appears among the checks, so the PR looks green.
