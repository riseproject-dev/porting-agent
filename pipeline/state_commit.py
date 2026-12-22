# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Build and publish one state-only commit on control ``main``.

* Build: a commit whose parent is the expected ``main`` tip and whose tree
  is that tip's tree plus the staged state files, using a private index (the
  working tree is never touched, so unrelated files cannot ride along). The
  commit of a migration (``removed``) also removes the one-shot migrations
  that ran, in that same commit (``state.MIGRATION_FILE``).
* Validate: ``state.validate_state_diff`` against the trusted parent.
* Publish (``push``): a plain fast-forward push of that exact commit. On
  rejection (an unrelated commit landed on ``main``), refetch, rebase the
  commit on the new tip (``replay``) when that tip left ``.state`` and every
  path of the commit as the commit's parent had them, validate, and push
  again a bounded number of times. When the tip moved them, the commit is
  dropped: the checkout moves to the tip, and the next tick computes the
  state from it. Never force, never merge conflicting machine state, never
  repeat a remote effect to obtain a receipt.
* Follow (``follow``): the checked-out branch moves to the commit that
  landed, or to the tip when the commit was dropped, so the next tick in the
  same checkout (``python -m pipeline loop``) starts from ``main``.

Publishing is refused unless the reviewed policy has ``read_only: false``.
The App token with ``contents: write`` and the ``protect-main-history``
ruleset that permit the push are described in
``docs/security/state-publication.md``.
"""

from __future__ import annotations

import logging
import os
import subprocess
import tempfile
import time
from pathlib import Path

from pipeline import state
from pipeline.common import canonical_json

LOG = logging.getLogger("porting.controller.state_commit")

# Pushes of one state commit, the first included.
MAX_ATTEMPTS = 4
# Seconds to wait before each new fetch of the tip after GitHub refused or
# dropped one (git exits 128 on a transient server or network error).
FETCH_BACKOFF = (3, 6)


class PublishError(RuntimeError):
    pass


class StateMoved(PublishError):
    """The tip of ``main`` moved ``.state`` or a path of the commit since its
    parent: the commit was computed from a state ``main`` no longer has."""


def _git(repo: Path, *args: str, env: dict | None = None, input: str | None = None,
         check: bool = True) -> subprocess.CompletedProcess:
    e = dict(os.environ)
    e.update(env or {})
    return subprocess.run(["git", "-C", str(repo), "-c", "core.hooksPath=/dev/null", *args],
                          capture_output=True, text=True, env=e, input=input, check=check)


def _fetch_tip(repo: Path, remote: str, branch: str) -> None:
    """Fetch ``remote/branch`` into ``refs/porting-agent/tip``; a failed fetch
    is sent again after each delay of ``FETCH_BACKOFF``, then fails with
    git's own message."""
    for delay in (*FETCH_BACKOFF, None):
        p = _git(repo, "fetch", "--quiet", remote, f"+refs/heads/{branch}:refs/porting-agent/tip",
                 check=False)
        if p.returncode == 0:
            return
        if delay is None:
            raise PublishError(f"fetch of {branch} failed: {p.stderr.strip()[:300]}")
        time.sleep(delay)


def build(repo: Path, parent: str, records: dict[str, dict], message: str,
          removed: tuple[str, ...] = (), env: dict | None = None) -> str:
    """Return the SHA of a new commit: ``parent`` + ``records`` (path ->
    record), without the files ``removed``: one-shot migration files, and
    state files of a retired kind (``state.retired_path``). ``env`` names
    the author and committer (``GIT_AUTHOR_NAME`` and the others); git's
    configured identity otherwise."""
    with tempfile.TemporaryDirectory() as tmp:
        index = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
        _git(repo, "read-tree", parent, env=index)
        for path, rec in sorted(records.items()):
            if not path.startswith(".state/"):
                raise PublishError(f"refusing to stage {path}")
            blob = _git(repo, "hash-object", "-w", "--stdin", input=canonical_json(rec)).stdout.strip()
            _git(repo, "update-index", "--add", "--cacheinfo", f"100644,{blob},{path}", env=index)
        for path in removed:
            if not (state.MIGRATION_FILE.fullmatch(path) or state.retired_path(path)):
                raise PublishError(f"refusing to remove {path}")
            _git(repo, "rm", "--cached", "--quiet", "--ignore-unmatch", "--", path, env=index)
        tree = _git(repo, "write-tree", env=index).stdout.strip()
    return _git(repo, "commit-tree", tree, "-p", parent, "-m", message, env=env).stdout.strip()


def _changes(repo: Path, parent: str, commit: str) -> list[tuple[str, str, str]]:
    """The paths ``commit`` changes on ``parent``: (path, mode, blob), with
    an empty mode for a path it removes."""
    raw = _git(repo, "diff-tree", "-r", "-z", "--no-renames", "--no-commit-id",
               parent, commit).stdout
    fields = raw.split("\0")
    out = []
    for meta, path in zip(fields[0::2], fields[1::2]):
        if not meta:
            continue
        _old_mode, new_mode, _old_sha, new_sha, status = meta.lstrip(":").split()
        out.append((path, "" if status == "D" else new_mode, new_sha))
    return out


def _entry(repo: Path, rev: str, path: str) -> str:
    """The object a path names at ``rev``, or ``""`` when it has none."""
    return _git(repo, "rev-parse", "--verify", "--quiet", f"{rev}:{path}", check=False).stdout.strip()


def replay(repo: Path, commit: str, tip: str) -> str:
    """The commit ``commit`` made again on ``tip``: the same changes, author,
    committer and message. Refused (``PublishError``) when ``tip`` moved
    ``.state`` or a path the commit changes since the parent of ``commit``:
    the state of the commit was computed from that parent, and only the
    next tick may compute it from the tip."""
    parent = _git(repo, "rev-parse", f"{commit}^").stdout.strip()
    if _entry(repo, tip, state.STATE_ROOT) != _entry(repo, parent, state.STATE_ROOT):
        raise StateMoved(f"the state on main changed since {parent[:12]}")
    changes = _changes(repo, parent, commit)
    for path, _mode, _blob in changes:
        if _entry(repo, tip, path) != _entry(repo, parent, path):
            raise StateMoved(f"{path} changed on main since {parent[:12]}")
    fmt = "%an%x00%ae%x00%cn%x00%ce%x00%B"
    an, ae, cn, ce, message = _git(repo, "log", "-1", f"--format={fmt}", commit).stdout.split("\0", 4)
    env = {"GIT_AUTHOR_NAME": an, "GIT_AUTHOR_EMAIL": ae,
           "GIT_COMMITTER_NAME": cn, "GIT_COMMITTER_EMAIL": ce}
    with tempfile.TemporaryDirectory() as tmp:
        index = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
        _git(repo, "read-tree", tip, env=index)
        for path, mode, blob in changes:
            if mode:
                _git(repo, "update-index", "--add", "--cacheinfo", f"{mode},{blob},{path}", env=index)
            else:
                _git(repo, "rm", "--cached", "--quiet", "--ignore-unmatch", "--", path, env=index)
        tree = _git(repo, "write-tree", env=index).stdout.strip()
    return _git(repo, "commit-tree", tree, "-p", tip, "-m", message.rstrip("\n"),
                env=env).stdout.strip()


def push(repo: Path, commit: str, policy: dict, *, remote: str = "origin",
         branch: str = "main") -> str:
    """Push the state commit ``commit`` to ``remote/branch`` as a plain
    fast-forward, and return the sha that landed. When ``branch`` moved
    since the parent of ``commit`` (another commit landed while the tick
    ran), fetch the new tip, rebase the commit on it (``replay``), validate
    the result against the tip, and push again, at most ``MAX_ATTEMPTS``
    pushes in all. Never forces and never merges.

    The checked-out branch follows the commit that landed (``follow``).
    When the tip moved ``.state`` or a path of the commit (``StateMoved``),
    the commit is dropped and the checkout follows the tip instead, so the
    next tick computes the state from ``main``."""
    if policy.get("read_only", True):
        raise PublishError("policy is read-only; state publication disabled")
    original = commit
    for attempt in range(1, MAX_ATTEMPTS + 1):
        LOG.info("push %s to %s/%s (attempt %d of %d)", commit[:12], remote, branch,
                 attempt, MAX_ATTEMPTS)
        p = _git(repo, "push", "--porcelain", remote, f"{commit}:refs/heads/{branch}", check=False)
        if p.returncode == 0:
            LOG.info("pushed %s to %s/%s", commit[:12], remote, branch)
            follow(repo, original, commit)
            return commit
        said = p.stdout + p.stderr
        if not any(word in said for word in ("rejected", "non-fast-forward", "fetch first")):
            raise PublishError(f"push failed: {said.strip()[:300]}")
        LOG.warning("%s/%s moved: the push of %s was rejected", remote, branch, commit[:12])
        if attempt == MAX_ATTEMPTS:
            break
        _fetch_tip(repo, remote, branch)
        tip = _git(repo, "rev-parse", "refs/porting-agent/tip").stdout.strip()
        removed = tuple(path for path, mode, _blob in _changes(repo, f"{original}^", original)
                        if not mode)
        try:
            commit = replay(repo, original, tip)
        except StateMoved as error:
            moved = follow(repo, original, tip)
            raise StateMoved(f"{error}; the commit is dropped"
                             + (f", the checkout moved to {tip[:12]}" if moved else "")
                             + ", and the next tick computes the state again") from None
        rep = state.validate_state_diff(repo, tip, commit, policy, removed)
        if not rep.ok:
            raise PublishError("the replayed state commit failed final-tree validation: "
                               + "; ".join(rep.problems[:5]))
        LOG.info("replayed %s on the new tip %s as %s", original[:12], tip[:12], commit[:12])
    raise PublishError(f"{branch} kept moving; the push of {original[:12]} gave up after "
                       f"{MAX_ATTEMPTS} attempts")


def follow(repo: Path, original: str, target: str) -> bool:
    """Move the checked-out branch from the state commit ``original`` to
    ``target``: the commit that landed on ``main``, or its tip when
    ``original`` was dropped. The working tree and the index follow, as a
    checkout does. Nothing moves when ``HEAD`` is not ``original`` (the
    commit was not made in this checkout), or when a change in the working
    tree is in the way; returns whether the branch moved."""
    head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    if head == target:
        return True
    if head != original:
        LOG.warning("HEAD is not %s: the checkout stays at %s", original[:12], head[:12])
        return False
    # A two-tree merge needs the index up to date with the working tree; the
    # state commit reset it from HEAD (``commit.commit``).
    _git(repo, "update-index", "-q", "--refresh", check=False)
    moved = _git(repo, "read-tree", "-m", "-u", original, target, check=False)
    if moved.returncode:
        LOG.warning("the checkout stays at %s: %s", original[:12], moved.stderr.strip()[:300])
        return False
    _git(repo, "update-ref", "-m", f"porting-agent: follow main to {target[:12]}", "HEAD",
         target, original)
    LOG.info("the checkout moved from %s to %s", original[:12], target[:12])
    return True


def records_from_checkout(root: Path, base: str, repo: Path | None = None, *,
                          retired: bool = False) -> dict[str, dict]:
    """State files changed in the working tree relative to ``base``
    (added or modified only), as path -> record: what the state commit of a
    tick (``pipeline.commit``) and of the migration job publishes. With
    ``retired`` (the migration job), the deletion of a file of a retired
    kind is no record and no error: ``retired_from_checkout`` lists them."""
    import json
    repo = repo or root
    out = _git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--", ".state").stdout
    records: dict[str, dict] = {}
    for entry in filter(None, out.split("\0")):
        code, path = entry[:2], entry[3:]
        if retired and "D" in code and "R" not in code and state.retired_path(path):
            continue
        if "D" in code or "R" in code:
            raise PublishError(f"{path}: deletions/renames are not state updates")
        if path.endswith(".json"):
            records[path] = json.loads((root / path).read_text(encoding="utf-8"))
    return records


def retired_from_checkout(root: Path, repo: Path | None = None) -> tuple[str, ...]:
    """The state files of a retired kind (``state.retired_path``) that a
    one-shot migration deleted from the working tree."""
    out = _git(repo or root, "status", "--porcelain=v1", "-z", "--untracked-files=no",
               "--", ".state").stdout
    return tuple(sorted(entry[3:] for entry in filter(None, out.split("\0"))
                        if "D" in entry[:2] and state.retired_path(entry[3:])))


def removed_migrations(root: Path, repo: Path | None = None) -> tuple[str, ...]:
    """The one-shot migration files the migration job removed from the
    working tree after it ran them (``migrate.run``)."""
    out = _git(repo or root, "status", "--porcelain=v1", "-z", "--untracked-files=no",
               "--", "migrations", "tests").stdout
    return tuple(sorted(entry[3:] for entry in filter(None, out.split("\0"))
                        if "D" in entry[:2] and state.MIGRATION_FILE.fullmatch(entry[3:])))
