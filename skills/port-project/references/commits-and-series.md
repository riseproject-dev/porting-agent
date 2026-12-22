# Commits and the series

The series is developed as it will go upstream. The submission drops the `{debug}` commits, and
can reword and squash the others, but it can never split a commit or change code. So the split,
the order and the content of every commit are decided while developing.

## The shape

1. **Upgrades first, one per commit.** When riscv64 needs a newer version of something the
   project pins (an action such as `actions/checkout` or `actions/setup-python`, cibuildwheel, a
   manylinux image, a runner image, a tool a step installs), upgrade it in its own commit, and
   say in the message why riscv64 needs it. One commit per upgrade, or per group that only works
   together. Upgrade only what riscv64 needs.
2. **Prerequisite fixes next.** A real bug outside riscv64 that blocks the port, or a pin that
   upstream needs too (a job pinned to `ubuntu-24.04` because `ubuntu-latest` broke it), in its
   own commit, so upstream can review it or drop it if another PR fixes it first.
3. **The riscv64 commit last.** It adds riscv64 and nothing else: the matrix row or list entry,
   and the steps only riscv64 runs. Changes that only work together (a `pyproject.toml` entry
   and the workflow that reads it) stay together in it.
4. **`{debug}` commits on top**, one concern each, workflow files only (see
   [fork-validation.md](fork-validation.md)).

"break down the commit into bits and pieces that have to do with versions updates first, and
riscv64 last" is the owner's review that set this shape.

## Each commit stands on its own

- Every commit builds and passes the tests of what it touches. An upgrade commit makes the old
  configuration valid under the new version (cibuildwheel 3 rejects selectors for interpreter
  groups it no longer enables, even when they are skipped).
- An upgrade never disables or drops a job or step (a coverage upload, a lint) without saying why.
- An upgrade whose defaults changed for the other platforms (cibuildwheel 3 dropped PyPy,
  `auto32` and manylinux2014 defaults) either keeps them explicitly or is scoped to riscv64; say
  in the PR what changes for existing users.

## Fixups are folded in

- Fold every review fix into the commit of the feature it changes. No "fix", "rework", "restore"
  or revert commits, and no code that a later commit removes again: when a workaround becomes
  unnecessary, rewrite the series from the base instead of adding its revert.
- Keep the previous head on a branch before a force-push when a reviewer will want to compare.
- Never force-push over a commit the owner of the work signed by hand: the signature is lost.
- Do not squash commits that the project will squash when it merges, and do squash when its
  contributing guide or a reviewer requires one commit.

## Messages

- Follow the project's conventions, measured from its history: title length, prefix or scope,
  capitalization, wrap width, trailers, issue references. Write them that way from the first
  commit, so the submission is a cherry-pick with no rewording.
- The body says what the commit adds, why, and how it was tested. For code that uses extensions:
  which extensions, which toolchains with their minimum versions, the reason for any inline
  assembly, and the QEMU profiles and VLENs it was tested with.
- Keep what CI ran and what ran locally apart: name the compilers and versions of each.
- A commit that adds or relies on `ubuntu-24.04-riscv` mentions `RISC-V GitHub Runners [1]` and
  ends with `[1]: https://ci.riseproject.dev/`. In the PR description, use an inline link
  instead: GitHub renders a bare `[1]` without its target.
- A subject prefix in square brackets (`[CI]`) is stripped by `git am`: use `ci:` in the commit
  and the brackets only in the PR title, if the project uses them.
- No mention of AI tools, assistants or generators anywhere.
- A changelog or news fragment named after a commit SHA breaks on the next rewrite: name it after
  the PR number when the project allows it, or order the series so the named commit never changes.

## Related changes

A project that imports contributions one pull request at a time (abseil-cpp) will take a
multi-feature series as one PR per commit. Order such a series so dependencies go one way:
detection first, then each backend that uses it.
