# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The state commit of a tick or of a migration, and its push.

The tick (and ``python -m pipeline migrate``) writes its state into the
checkout, then makes one validated commit on top of ``HEAD``
(``state_commit.build`` with a private index, checked by
``state.validate_state_diff``) and moves the checked-out branch to it. It
does not push: the ``tick`` and ``migrate`` jobs push the commit in a step of
their own (``python -m pipeline push``), and ``--push`` pushes it from a
workstation. A push is a plain fast-forward of ``main``; when ``main`` moved
while the tick ran, the commit is replayed on its new tip
(``state_commit.push``).
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from urllib.parse import quote

from pipeline import collect, state, state_commit
from pipeline.common import CONTROL_REPO

LOG = logging.getLogger("porting.controller.commit")


class CommitError(RuntimeError):
    pass


def identity(api: collect.Api, environ=os.environ) -> dict[str, str]:
    """The author and committer of the state commit: the bot user of the App
    whose token the tick holds (``APP_SLUG``), or the identity git is
    configured with when no App is named (a commit made on a workstation)."""
    slug = environ.get("APP_SLUG", "")
    if not slug:
        return {}
    name = f"{slug}[bot]"
    user = api.get(f"/users/{quote(name)}") or {}
    if not isinstance(user.get("id"), int):
        raise CommitError(f"the bot user {name} could not be read")
    email = f"{user['id']}+{name}@users.noreply.github.com"
    return {"GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email,
            "GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email}


def commit(root: Path, policy: dict, message: str, author: dict[str, str], *,
           migration: bool = False) -> str | None:
    """Commit the state files the tick wrote into the checkout on top of
    ``HEAD``, and move the checked-out branch to that commit. Returns its
    sha, or ``None`` when the state changed nothing.

    With ``migration``, the commit also removes the one-shot migrations that
    ran and the state files of a retired kind they deleted
    (``state_commit.removed_migrations``, ``state_commit.retired_from_checkout``)."""
    if policy.get("read_only", True):
        raise CommitError("the policy is read-only; no state is committed")
    records = state_commit.records_from_checkout(root, "HEAD", retired=migration)
    removed = (state_commit.removed_migrations(root) + state_commit.retired_from_checkout(root)
               if migration else ())
    if not records and not removed:
        return None
    git = state_commit._git
    parent = git(root, "rev-parse", "HEAD").stdout.strip()
    sha = state_commit.build(root, parent, records, message, removed, env=author)
    if git(root, "rev-parse", f"{sha}^{{tree}}").stdout == \
            git(root, "rev-parse", f"{parent}^{{tree}}").stdout:
        return None
    report = state.validate_state_diff(root, parent, sha, policy, removed)
    if not report.ok:
        raise CommitError("the state commit failed final-tree validation: "
                          + "; ".join(report.problems[:5]))
    git(root, "update-ref", "-m", message, "HEAD", sha, parent)
    # The index follows the new commit; the working tree already holds it.
    git(root, "read-tree", "HEAD")
    LOG.info("committed state %s on %s", sha, parent)
    return sha


def push(root: Path, policy: dict, sha: str | None = None, remote: str = "origin",
         branch: str = "main") -> str:
    """Push the state commit ``sha`` (``HEAD`` when unset) to
    ``remote/branch`` as a fast-forward, with the credentials git has for
    ``remote``, replayed on the tip when another commit landed there first
    (``state_commit.push``). Returns the sha that landed."""
    sha = sha or state_commit._git(root, "rev-parse", "HEAD").stdout.strip()
    collect.write("PUSH", f"{CONTROL_REPO} {sha}:{branch}")
    try:
        return state_commit.push(root, sha, policy, remote=remote, branch=branch)
    except (state_commit.PublishError, state_commit.subprocess.CalledProcessError) as error:
        detail = getattr(error, "stderr", None) or str(error)
        raise CommitError(f"the push of the state commit failed: {detail.strip()[:300]}") from error


def command(root: Path, policy: dict, sha: str) -> int:
    """``python -m pipeline push SHA``: the step of the ``tick`` and
    ``migrate`` jobs that publishes their commit. Prints the sha that
    landed; exits 1 when it could not be pushed."""
    import sys
    logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    collect.configure(dry_run=bool(policy.get("read_only", True)))
    try:
        landed = push(root, policy, sha)
    except (CommitError, collect.CollectError) as error:
        print(f"::error::{error}", file=sys.stderr)
        return 1
    print(landed)
    return 0
