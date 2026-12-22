# What the change contains

A riscv64 port is accepted when a maintainer can read it in a minute and see that riscv64
now gets what aarch64 already gets, in the same place, at no new cost. Every rule below
comes from a review that asked for the opposite to be undone (see
[review-feedback.md](review-feedback.md)).

## Do what aarch64 gets

Find the nearest architecture precedent before you write anything: aarch64 first, then
s390x, ppc64le, loong64 or armv7. Record which one you follow. Then give riscv64:

- the same build, through the same tool and on the same kind of host;
- the same tests, no more and no less: a project that only builds aarch64 wheels and tests
  them on x86_64 does not get a riscv64 test job ("If it isn't tested on aarch64, no need
  to test it on riscv64");
- the same release path: the same artifact names, the same publish job, the same
  documentation row.

The reverse holds too. Do not leave riscv64 out of something every other architecture
does (excluded on pull requests, an older tool version, a different download source), and
when a setting is harmless everywhere, prefer it everywhere to a riscv64-only branch.

When a riscv64 row truly needs something the others do not, scope it to riscv64 and say
why. A timeout multiplier that only the slow runner needs goes in the riscv64 row only, or
it can hide performance bugs on the fast ones.

## Extend what exists

- Add `riscv64` to the list that already names the architectures: the matrix, the
  `CIBW_ARCHS_LINUX` list, the `target:` list, the goreleaser `goarch`, the buildx
  `platforms`, the `case` of a build script. Look for every such list: a project can name
  its architectures in the workflow matrix and again in `pyproject.toml` or a script, and
  the build silently selects nothing when one is missed.
- A new job, a new step or a copy of a step needs a reason. "Why is that a whole new job?"
  is the most expensive review comment: it means rewriting the series.
- Put a new row next to the precedent, in the same order (after aarch64), with the same
  naming.

## Trace the whole graph

Before deciding which files change, follow riscv64 through every stage, and list every path that
may need it, even when the first patch touches only a few:

- **build:** the workflows, the workflows they call (reusable workflows, local and composite
  actions), and the build configuration;
- **test:** the test jobs and the configuration that selects the tests;
- **release:** the workflows and scripts that publish, and what consumes their artifacts
  (artifact validation, checker scripts, a separate release repository);
- **packaging:** package and module metadata and distribution manifests (`pyproject.toml`,
  `Cargo.toml`, `go.mod`, `package.json`, `pom.xml`, goreleaser, nfpm);
- **documentation:** the supported-platform lists and installation pages;
- **native sources:** architecture-specific code (assembly, intrinsics, architecture tables and
  `switch`es, build tags, per-architecture boot or loader code).

Do not stop at the first file that seems sufficient: sibling workflows that build the same
artifacts, and the jobs that consume them, are where a half-done port shows.
- Give an architecture its own `case` branch when the code has one per architecture; do
  not fold it into another branch.

## Every line needs a reason

The largest review category is "is this really necessary?". Before delivering, read the
diff line by line and ask, for each line: does riscv64 fail without it? Remove what does
not. That includes:

- extra environment variables, venvs, pins and install steps copied from another project
  or from a debugging session;
- a tool installed differently on riscv64 when the standard way works (see
  [github-ci.md](github-ci.md#a-runner-gap-is-a-runner-bug));
- comments that narrate the change. Add a short comment only where a reader would ask why,
  and put the full reason in the commit message.

A line that is needed but not obvious gets its reason in the commit message ("Describe it
in the commit description if it's really necessary").

## Smallest scope

- No unrelated refactor, formatting, dependency or version change. A version upgrade that
  riscv64 needs is its own commit (see [commits-and-series.md](commits-and-series.md)).
- Do not rewrite a project's workflow to make riscv64 fit unless the maintainers ask for it.
- A risky global change (a major version of a build tool whose defaults changed) can be
  scoped to the riscv64 row when the other rows depend on the old behavior, or done
  globally in its own commit with every effect on the other rows checked and disclosed.
- A real bug outside riscv64 that blocks the port (a test that leaks threads, a CMake idiom
  a newer CMake rejects) is fixed in its own commit before the riscv64 commit, when the
  scope allows it, and is worth sending upstream on its own.
- Pre-existing breakage of upstream CI (retired actions, runtimes a runner no longer has)
  is not yours to fix in the series: offer a separate PR.

## Leave the project's own files alone

- Changelog, news fragments, `README`, docs and `AUTHORS` change only when the project's
  contributing guide or its recent history shows contributors change them for a change like
  this one, and then in the project's format. That you are allowed to change a file is not
  evidence that you should. When the convention is unclear or contradictory, leave the file
  alone and say why. A file name or entry that embeds a commit SHA breaks on the next
  force-push: use the PR number when the convention allows it.
- A generated file (a workflow written by `maturin generate-ci`, a cibuildwheel template, a
  lock file) is changed through its source. If regenerating is not possible, say why in
  the PR and offer both ways to the maintainer.
- Do not disable or drop a job or step (coverage upload, lint) as part of the change
  without saying why.

## Ask, do not guess

When maintainer intent or scope is unclear, or the evidence does not settle the choice
(QEMU or the native runner, a global upgrade or a scoped one), ask the human who owns the
work, with the options and a recommendation. A question costs one round trip; a wrong
guess costs a review and a rewrite.
