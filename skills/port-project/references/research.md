# Researching a project before porting it

A port that ignores what the project already decided gets the same answer the last attempt got.
Research the project's history, not only its checkout, before deciding what to change. Every
finding needs its source: a URL, a commit, a run. Read the sources themselves, not search
snippets, and say what you verified and what you infer.

## Prior riscv64 work

- Search the project's whole issue and pull request corpus, in every state (open, closed,
  merged, unmerged, superseded), for RISC-V, riscv64, rv64 and RVV, and for architecture and
  platform support in general, release artifacts and the native dependencies that matter.
  Use several queries and follow the pagination: absence in one search page, or in a
  checkout, proves nothing.
- Read every relevant discussion, and the predecessors and follow-ups it links. Record the
  approaches that were accepted and those that were rejected, why, the objections that are
  still open, and who decided.
- Look outside the repository too: a separate release or wheels repository, a packaging fork
  that produces the real artifacts, a distribution that already patches riscv64 in.

## Maintainers and their decisions

- Read the actual review threads of the relevant pull requests, not only their titles or
  whether they merged.
- Identify the maintainers, reviewers and release owners from evidence: who reviews and merges,
  `CODEOWNERS`, governance and contributing documents.
- Record their stated constraints and earlier decisions (no third-party runners, no new
  architectures without a user, QEMU only, a CI budget). Never guess what a maintainer wants: an
  unclear position is a question for the human who owns the work.

## CI, build, test and release

- Read the current workflows and their history (`git log --follow` on each, and blame where a
  line's origin matters), the results of recent runs, and how architecture support was added
  before.
- Find the architecture precedent (see [github-ci.md](github-ci.md#choose-the-path-the-project-already-uses))
  and every guard that stops a job outside the upstream repository
  (`if: github.repository == 'owner/repo'`).
- Follow the release path to its end: which workflow builds the artifacts, which publishes them,
  on which event, and whether another repository or service takes over. See
  [releasing.md](releasing.md).
- Note every tool, image and prebuilt binary the CI downloads: each one needs a riscv64 build.

## Documentation and channels

- Read the contributing, governance, packaging and architecture documentation, the website,
  the release notes.
- Find the project's other channels from its own sources (a mailing list, a forum, a chat, a
  blog) and search them for past platform discussions. A channel you could not find needs the
  search that shows it does not exist, not an assumption.

## The ecosystem

- Audit every direct and transitive build and test dependency, and every tool, for
  linux/riscv64 in its ecosystem's registry: what to check per language is in the language
  files ([Python](../languages/python/GUIDE.md), [Rust](../languages/rust.md),
  [Go](../languages/go.md), [C and C++](../languages/c-cpp.md), [Java](../languages/java.md),
  [JavaScript](../languages/javascript.md)), and every base image as
  [containers.md](containers.md) says.
- Distinguish build, runtime, test and optional dependencies where the data supports it.
- RISE keeps reports on the riscv64 state of many projects in
  `riseproject-dev/sw-ecosystem` (`project-reports/` and `projects.yml`): read the full report
  of the project when there is one, follow its evidence, and check each finding against what
  upstream says today.

## Check a hypothesis on riscv64

When a question can be settled by running something (does this dependency build, does this
test fail), run it in a riscv64 container rather than reasoning about it, and record what ran
and its result. A check that could not run is not evidence.
