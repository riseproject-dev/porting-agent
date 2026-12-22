# Working with upstream maintainers

Upstream maintainers owe the port nothing. Of the first 79 upstream PRs, 11 were merged and 6
closed without merging, and the objections were almost never about the code: they were about why
the project should carry riscv64, and what it would cost them. Everything below answers one of
those two questions before it is asked.

These rules are for the PR text, and for whoever answers on the PR.

## Say why

"What's the background here?" and "who needs this?" are the most frequent questions, and the most
frequent reason a PR is closed (truss, mongo-python-driver, cbor2). Put the answer in the PR
description:

- Why riscv64: Python, and the ecosystem, now support linux/riscv64; users installing the project
  on riscv64 get a source build today, which is slow and needs a compiler and the native
  dependencies.
- Why this project, with the links that show it. A maintainer who found these links on their own
  said "it would have been nice to have these links in the PR description already".
  - Python: it is among the most downloaded packages on PyPI, or a dependency of one, and is on
    the RISE dashboard of riscv64 wheels (https://pypi.riseproject.dev/dashboard/). Link the RISE
    background (https://riseproject.dev/2026/08/24/python-now-officially-supports-risc-v/).
  - Any other project: link where it stands on the RISE roadmap (https://riseproject.dev/roadmap/
    and https://riseproject-dev.github.io/sw-ecosystem/roadmap/).
- Be honest about demand: say when you know of no user of the project on riscv64. A maintainer who
  thinks they were misled about a use case closes the PR; one told plainly can still say yes.

Some projects accept contributions only from their users (a contribution policy), or would rather
archive than add wheels: accept the answer, thank them, and close.

## Say what it costs

- **A runner app.** When the change uses `ubuntu-24.04-riscv`, say that the RISE RISC-V Runners
  GitHub App must be installed, what permission it needs, and that jobs stay queued until it is.
  Link https://ci.riseproject.dev/ and its install steps. Several maintainers only found out from
  a job queued for a day.
- **The alternative.** Offer QEMU on a GitHub-hosted runner in the same breath, with its cost
  (builds 10 to 15 times slower, no native test). Maintainers who dislike third-party
  infrastructure, especially in their release workflow, asked for exactly that (asyncmy,
  pycryptodome, glcontext, ciso8601). Do not argue for the native runner.
- **Build time and CPU.** Say how long the riscv64 jobs take, and how that compares with the other
  architectures. A maintainer asked "why did you ask for me to use CPU cycles?".
- **Every temporary fork adjustment** the CI evidence relied on (macOS skipped on the fork, a
  trigger added for the fork), so nobody mistakes it for part of the change.

## Follow the project's process

- Fill the PR template exactly: keep every section heading of the template as a heading, fill
  every section, and answer every checklist item honestly (check only what is true of the change,
  and explain an item that does not apply). The project's contributing instructions decide the
  rest of the description. Leave legal checkboxes (copyright assignment, a CLA, a contributor agreement) for the human: an
  agreement is signed by a person. When the CLA cannot be signed, the PR is closed.
- Sign commits when the project requires signed commits.
- Change the source of a generated file, not the file (see [releasing.md](releasing.md)).
- Follow the project's changelog and news-fragment conventions only where it has them, in its
  format (write `riscv64` as an inline literal in a reST fragment, or a spell check fails). Some
  maintainers write the changelog at release time: offer, do not add.
- Use the action and tool versions current for the project (a maintainer noticed an outdated
  `docker/setup-qemu-action`).
- Put issue references where the project puts them (often the PR body, not the commit).

## Answer like a person

"we expect bidirectional comms in reviews, not slop" is what one maintainer wrote. A reply:

- answers what was asked, with the facts and the evidence (a run, a number, a commit), and nothing
  else;
- does not repeat itself, and is posted once;
- says "I don't know" or "I'll check" rather than guessing;
- thanks, without flattery.

A question, a discussion of motivation, an acknowledgement, or one maintainer asking another to
confirm, needs a human reply and no new commit: pushing in answer to a conversation churns a
branch a maintainer may already have approved. A question about AI or automated authorship, about
identity, or about the contributor's policy, is answered by the human.

Before acting on feedback, check its time and the commit it was written on against the pushed
revisions: it may already be addressed.

## When the request widens the scope

A maintainer may ask for something outside the agreed scope (a changelog line, a rebase onto a
newer base, a change to a job that appeared upstream after the base, a different topology). Do not
ship a partial revision: lay the options out to the human who owns the work and let them decide. A
rebase is often the cleaner answer when upstream has both fixed and restructured the file the series
changes.

## Fix shared tooling

When a failure is in a tool many projects share (cibuildwheel, maturin-action, a manylinux image, a
setup action), the fix belongs in that tool, and maintainers will say so ("maybe consider upstreaming
a patch to `cibuildwheel`?"). Report or fix it there, and keep the project's change to what it needs
until the tool is released.

## Wait well

A gentle ping after a week of silence, naming what is ready ("the commit is now signed and CI is
green"), is fine. Holidays, release freezes and "I'll let this sit" are answers: leave the PR alone.
