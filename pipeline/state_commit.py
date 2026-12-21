# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Build and publish one state-only commit on control ``main``.

* Build: a commit whose parent is the expected ``main`` tip and whose tree
  is that tip's tree plus the staged state files, using a private index (the
  working tree is never touched, so unrelated files cannot ride along). The
  commit of the migration job (``--migration``) also removes the one-shot
  migrations that ran, in that same commit (``state.MIGRATION_FILE``).
* Validate: ``state.validate_state_diff`` against the trusted parent.
* Publish: a plain fast-forward push of that exact commit. On rejection
  (an unrelated commit landed on ``main``), refetch, call ``recheck`` so the
  caller re-verifies the affected work preconditions on the new tip, rebuild
  and retry a bounded number of times. Never force, never merge conflicting
  machine state, never repeat a remote effect to obtain a receipt.

Publishing is refused unless the reviewed policy has ``read_only: false``.
The App token with ``contents: write`` and the ``protect-main-history``
ruleset that permit the push are described in
``docs/security/state-publication.md``.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Callable

from pipeline import state
from pipeline.common import canonical_json

MAX_ATTEMPTS = 4
# Seconds to wait before each new fetch of the tip after GitHub refused or
# dropped one (git exits 128 on a transient server or network error).
FETCH_BACKOFF = (3, 6)


class PublishError(RuntimeError):
    pass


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


def publish(repo: Path, *, remote: str, branch: str, records_for: Callable[[str], dict[str, dict]],
            message: str, policy: dict, recheck: Callable[[str], bool] | None = None,
            removed: tuple[str, ...] = ()) -> str | None:
    """Publish state as a fast-forward of ``remote/branch``, or nothing
    (``None``) when the records change nothing on the tip.

    ``records_for(tip)`` returns the records to write on top of ``tip``
    (reloading/recomputing from that tip is the caller's job). ``recheck(tip)``
    returns False if the affected work preconditions no longer hold on the new
    tip, in which case publication stops for a later tick. ``removed`` are
    the one-shot migration files, and the state files of a retired kind,
    the same commit removes.
    """
    if policy.get("read_only", True):
        raise PublishError("policy is read-only; state publication disabled")
    for _attempt in range(MAX_ATTEMPTS):
        _fetch_tip(repo, remote, branch)
        tip = _git(repo, "rev-parse", "refs/porting-agent/tip").stdout.strip()
        if recheck is not None and not recheck(tip):
            raise PublishError("preconditions changed on the new main tip; deferring")
        commit = build(repo, tip, records_for(tip), message, removed)
        if _git(repo, "rev-parse", f"{commit}^{{tree}}").stdout == \
                _git(repo, "rev-parse", f"{tip}^{{tree}}").stdout:
            # The tip holds these records already: a commit would be empty.
            return None
        rep = state.validate_state_diff(repo, tip, commit, policy, removed)
        if not rep.ok:
            raise PublishError("state commit failed final-tree validation: " + "; ".join(rep.problems[:5]))
        p = _git(repo, "push", "--quiet", "--porcelain", remote, f"{commit}:refs/heads/{branch}", check=False)
        if p.returncode == 0:
            return commit
        if "rejected" not in (p.stdout + p.stderr) and "non-fast-forward" not in (p.stdout + p.stderr) \
                and "fetch first" not in (p.stdout + p.stderr):
            raise PublishError(f"push failed: {p.stderr.strip()[:300]}")
    raise PublishError("main kept moving; giving up after bounded retries")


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


def main(argv=None) -> int:
    """python -m pipeline.state_commit [--remote origin] [--branch main] [--message M] [--migration]

    Publishes the state files changed in this checkout as one validated
    fast-forward commit on main. With ``--migration``, the same commit
    removes the one-shot migration files that the checkout no longer has. On a race, the records are re-applied on
    the new tip (they are full records keyed by path), revalidated, and only
    pushed if each record's revision has not moved backwards on the tip.
    """
    import argparse
    import json

    from pipeline.common import load_policy
    ap = argparse.ArgumentParser()
    ap.add_argument("--remote", default="origin")
    ap.add_argument("--branch", default="main")
    ap.add_argument("--message", default="porting-agent: update state")
    ap.add_argument("--migration", action="store_true")
    a = ap.parse_args(argv)
    root = Path(_git(Path("."), "rev-parse", "--show-toplevel").stdout.strip())
    policy = load_policy()
    records = records_from_checkout(root, "HEAD", retired=a.migration)
    removed = removed_migrations(root) + retired_from_checkout(root) if a.migration else ()
    if not records and not removed:
        print("no state changes")
        return 0

    def recheck(tip: str) -> bool:
        # A record on the new tip with a higher revision than ours means
        # another writer advanced that contribution: defer to the next tick.
        for path, rec in records.items():
            p = _git(root, "show", f"{tip}:{path}", check=False)
            if p.returncode != 0:
                continue
            cur = json.loads(p.stdout)
            if isinstance(cur.get("revision"), int) and isinstance(rec.get("revision"), int) \
                    and cur["revision"] > rec["revision"]:
                return False
        return True

    try:
        sha = publish(root, remote=a.remote, branch=a.branch, records_for=lambda tip: records,
                      message=a.message, policy=policy, recheck=recheck, removed=removed)
    except PublishError as e:
        print(f"::error::{e}")
        return 1
    print(sha or "no state changes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
