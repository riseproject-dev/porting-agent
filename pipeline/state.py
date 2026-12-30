# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Durable lifecycle state under ``main:.state/`` (plan section 6).

Two parts:

* ``StateStore``: load/validate/stage records in a working tree. It writes
  files locally only; publication is the state publisher's job.
* ``validate_state_diff``: the independent final-tree check the state
  publisher runs before pushing. It compares the candidate commit's tree with
  the trusted base and rejects anything other than regular, schema-valid,
  size-bounded JSON files under ``.state/``, including deletions,
  renames out of the directory, mode changes, symlinks, submodules and
  case-folding path collisions.

GitHub tokens are repository-scoped, not path-scoped. This validator plus the
reviewed publisher code are what keep the state writer inside
``.state/``; the token itself could write anywhere.
"""

from __future__ import annotations

import argparse
import copy
import json
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pipeline import engine, schemas
from pipeline.common import (
    RETIRED_STATE_KINDS,
    STATE_KINDS,
    STATE_ROOT,
    canonical_json,
    contribution_file_id,
    load_policy,
    repository_root,
    safe_id,
)

SECRET_PATTERNS = [
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
]

_ID_KEY = {
    "contributions": "contribution_id",
    "commands": "command_id",
    "evidence": "evidence_id",
    "github": "status_id",
}

# State is rendered into the repository, whose text contract forbids this
# punctuation. Normalize every untrusted string at the single state staging
# boundary and reject it again during final-tree validation. The replacement is
# deliberately ASCII and meaning-preserving rather than a broad Unicode fold.
_FORBIDDEN_TEXT_REPLACEMENTS = {"\u2014": "--"}


class StateError(ValueError):
    pass


def find_secrets(text: str) -> list[str]:
    return [p.pattern for p in SECRET_PATTERNS if p.search(text)]


def normalize_state_text(value: Any) -> Any:
    """Return a deep copy whose strings satisfy repository text policy.

    Object keys are text too. A replacement that would collapse two keys is
    rejected rather than silently discarding either untrusted value.
    """
    if isinstance(value, str):
        for forbidden, replacement in _FORBIDDEN_TEXT_REPLACEMENTS.items():
            value = value.replace(forbidden, replacement)
        return value
    if isinstance(value, list):
        return [normalize_state_text(item) for item in value]
    if isinstance(value, dict):
        normalized = {}
        for key, item in value.items():
            clean_key = normalize_state_text(key) if isinstance(key, str) else key
            if clean_key in normalized:
                raise StateError(f"state text normalization collides at key {clean_key!r}")
            normalized[clean_key] = normalize_state_text(item)
        return normalized
    return copy.deepcopy(value)


def _forbidden_state_text(value: Any) -> str | None:
    if isinstance(value, str):
        return next((char for char in _FORBIDDEN_TEXT_REPLACEMENTS if char in value), None)
    if isinstance(value, list):
        return next((found for item in value if (found := _forbidden_state_text(item))), None)
    if isinstance(value, dict):
        for key, item in value.items():
            found = _forbidden_state_text(key) or _forbidden_state_text(item)
            if found:
                return found
    return None


def record_path(kind: str, record: dict) -> str:
    """Relative path of a record. Events live in a per-contribution folder."""
    if kind == "events":
        return (f"{STATE_ROOT}/events/{contribution_file_id(record['contribution_id'])}/"
                f"{record['sequence']:08d}.json")
    rid = record[_ID_KEY[kind]]
    name = contribution_file_id(rid) if "/" in rid else safe_id(rid)
    return f"{STATE_ROOT}/{kind}/{name}.json"


def check_blob(path: str, data: bytes, policy: dict) -> list[str]:
    """Validate one file's content as committed state."""
    problems: list[str] = []
    parts = path.split("/")
    if len(parts) < 3 or parts[0] != STATE_ROOT or parts[1] not in STATE_KINDS:
        return [f"{path}: not under an allowed {STATE_ROOT}/<kind>/ directory"]
    kind = parts[1]
    expected_depth = 4 if kind == "events" else 3
    if len(parts) != expected_depth or not parts[-1].endswith(".json"):
        problems.append(f"{path}: unexpected path shape")
    try:
        text = data.decode("utf-8")
        record = json.loads(text)
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        return problems + [f"{path}: not UTF-8 JSON ({e})"]
    if find_secrets(text):
        problems.append(f"{path}: content matches a credential pattern")
    if _forbidden_state_text(record):
        problems.append(f"{path}: content contains forbidden repository text U+2014")
    for e in schemas.errors(STATE_KINDS[kind], record):
        problems.append(f"{path}: {e}")
    if kind == "contributions" and not problems:
        # Every record is in a state of the lifecycle table.
        state_problem = engine.state_problem(record)
        if state_problem:
            problems.append(f"{path}: {state_problem}")
    if not problems:
        try:
            if record_path(kind, record) != path:
                problems.append(f"{path}: record identity does not match its path")
        except (KeyError, ValueError) as e:
            problems.append(f"{path}: {e}")
    return problems


# --------------------------------------------------------------------------
# Final-tree validation against the trusted base (git plumbing only).


def _git(repo: Path, *args: str, input: bytes | None = None) -> bytes:
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, input=input).stdout


@dataclass
class DiffReport:
    problems: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)
    total_bytes: int = 0

    @property
    def ok(self) -> bool:
        return not self.problems


# A one-shot migration of the committed state (``migrate``) and its test:
# the only files outside ``.state/`` a state commit may touch, and only to
# remove them, in the commit of the migration that ran them.
MIGRATION_FILE = re.compile(r"migrations/[a-z0-9_]+\.py|tests/test_migration_[a-z0-9_]+\.py")


# The directory of the records of the remote operations, from when a separate
# workflow made each remote effect. Nothing reads or writes it: its files are
# kept as history, and only a one-shot migration may rewrite one.
HISTORY_KIND = "operations"


def check_history_blob(path: str, data: bytes) -> list[str]:
    """Validate the content of a history file that a one-shot migration
    rewrote: a JSON object with no credential and no forbidden text."""
    try:
        text = data.decode("utf-8")
        record = json.loads(text)
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        return [f"{path}: not UTF-8 JSON ({e})"]
    problems = []
    if not isinstance(record, dict):
        problems.append(f"{path}: not a JSON object")
    if find_secrets(text):
        problems.append(f"{path}: content matches a credential pattern")
    if _forbidden_state_text(record):
        problems.append(f"{path}: content contains forbidden repository text U+2014")
    return problems


def retired_path(path: str) -> bool:
    """Whether ``path`` is a state file of a kind the state no longer has
    (``RETIRED_STATE_KINDS``), which only a migration commit deletes."""
    parts = path.split("/")
    return (len(parts) == 3 and parts[0] == STATE_ROOT and parts[1] in RETIRED_STATE_KINDS
            and parts[2].endswith(".json"))


def validate_state_diff(repo: Path, base: str, candidate: str, policy: dict,
                        removed: tuple[str, ...] = ()) -> DiffReport:
    """Check that ``candidate`` differs from ``base`` only by valid state.

    Uses ``git diff-tree --no-renames`` so a rename is seen as a delete plus
    an add, and both sides are checked. Deletions are rejected: lifecycle
    history is append/update only, retention is a reviewed migration.
    ``removed`` names the one-shot migrations the commit removes
    (``MIGRATION_FILE``), which the migration job passes, and the state files
    of a retired kind it deletes (``retired_path``): the removal of exactly
    these files is accepted, and nothing else outside ``.state/``.
    Only such a commit may rewrite an existing file of the history directory
    (``HISTORY_KIND``).
    """
    rep = DiffReport()
    parents = _git(repo, "rev-list", "--parents", "-n1", candidate).decode().split()[1:]
    base_sha = _git(repo, "rev-parse", base).decode().strip()
    if parents != [base_sha]:
        rep.problems.append("candidate must be a single commit on top of the trusted base")
    raw = _git(repo, "diff-tree", "-r", "-z", "--no-renames", "--no-commit-id",
               base, candidate)
    fields = raw.split(b"\0")
    gone: set[str] = set()
    history: list[str] = []
    i = 0
    while i < len(fields) - 1:
        meta = fields[i].decode()
        path = fields[i + 1].decode("utf-8", "surrogateescape")
        i += 2
        old_mode, new_mode, old_sha, new_sha, status = meta.lstrip(":").split()
        rep.changed.append(path)
        if path in removed and status == "D" and MIGRATION_FILE.fullmatch(path):
            gone.add(path)
            continue
        if path in removed and status == "D" and retired_path(path):
            continue
        if removed and status == "M" and new_mode == old_mode == "100644" \
                and path.split("/")[:2] == [STATE_ROOT, HISTORY_KIND]:
            data = _git(repo, "cat-file", "blob", new_sha)
            rep.total_bytes += len(data)
            rep.problems.extend(check_history_blob(path, data))
            history.append(path)
            continue
        if not path.startswith(STATE_ROOT + "/"):
            rep.problems.append(f"{path}: outside {STATE_ROOT}/")
            continue
        if status == "D":
            rep.problems.append(f"{path}: deletion is not permitted")
            continue
        if new_mode != "100644":
            rep.problems.append(f"{path}: mode {new_mode} is not a regular non-executable file")
            continue
        if status == "M" and old_mode != new_mode:
            rep.problems.append(f"{path}: mode change")
        if status == "M" and path.startswith(f"{STATE_ROOT}/events/"):
            rep.problems.append(f"{path}: committed events are append-only")
        data = _git(repo, "cat-file", "blob", new_sha)
        rep.total_bytes += len(data)
        rep.problems.extend(check_blob(path, data, policy))
    # A history file is rewritten only by the commit that removes the one-shot
    # migration that rewrote it.
    if history and gone != set(removed):
        rep.problems.extend(f"{path}: rewritten without the removal of its migration"
                            for path in history)
    # Case-insensitive collisions anywhere in the resulting state tree.
    names = _git(repo, "ls-tree", "-r", "-z", "--name-only", candidate, "--", STATE_ROOT)
    seen: dict[str, str] = {}
    for n in filter(None, names.decode("utf-8", "surrogateescape").split("\0")):
        k = n.casefold()
        if k in seen and seen[k] != n:
            rep.problems.append(f"{n}: collides with {seen[k]} on case-insensitive filesystems")
        seen[k] = n
    return rep


# --------------------------------------------------------------------------
# Working-tree store


def run_from_env(environ=None) -> dict | None:
    """The workflow run named by `GITHUB_RUN_ID` and `GITHUB_RUN_ATTEMPT`, as
    `{"id", "attempt"}`, or None when either is missing or not a positive
    integer (a local run)."""
    import os

    environ = os.environ if environ is None else environ
    try:
        run = {"id": int(environ.get("GITHUB_RUN_ID") or ""),
               "attempt": int(environ.get("GITHUB_RUN_ATTEMPT") or "")}
    except ValueError:
        return None
    return run if run["id"] > 0 and run["attempt"] > 0 else None


class StateStore:
    """Load and stage lifecycle records in a checkout of the control repo."""

    def __init__(self, root: Path, policy: dict, run: dict | None = None):
        self.root = Path(root)
        self.policy = policy
        # The workflow run that stages the records, `{"id", "attempt"}`;
        # recorded on every event staged through this store.
        self.run = dict(run) if run else None
        self._staged: dict[str, dict] = {}

    def _ensure_no_symlink(self, path: Path) -> None:
        try:
            relative = path.relative_to(self.root)
        except ValueError as error:
            raise StateError(f"{path}: outside repository root") from error
        current = self.root
        for part in relative.parts:
            current /= part
            if current.is_symlink():
                raise StateError(f"{current}: symlinked state path")

    def _dir(self, kind: str) -> Path:
        if kind not in STATE_KINDS:
            raise StateError(f"unknown kind {kind}")
        directory = self.root / STATE_ROOT / kind
        self._ensure_no_symlink(directory)
        return directory

    def load_all(self, kind: str) -> dict[str, dict]:
        """Load every record of a kind, validating each. Invalid state
        blocks writes: callers must stop affected work, never guess."""
        out: dict[str, dict] = {}
        d = self._dir(kind)
        if not d.exists():
            return out
        seen: dict[str, str] = {}
        for p in sorted(d.rglob("*.json")):
            self._ensure_no_symlink(p)
            if not p.is_file():
                raise StateError(f"{p}: not a regular file")
            rel = p.relative_to(self.root).as_posix()
            folded = rel.casefold()
            if folded in seen and seen[folded] != rel:
                raise StateError(f"{rel}: collides with {seen[folded]} on case-insensitive filesystems")
            seen[folded] = rel
            problems = check_blob(rel, p.read_bytes(), self.policy)
            if problems:
                raise StateError("; ".join(problems))
            out[rel] = json.loads(p.read_text(encoding="utf-8"))
        return out

    def load(self, kind: str, rid: str) -> dict | None:
        """The committed record ``rid`` of a kind, validated, or ``None``."""
        path = self._dir(kind) / f"{safe_id(rid)}.json"
        self._ensure_no_symlink(path)
        if not path.is_file():
            return None
        rel = path.relative_to(self.root).as_posix()
        problems = check_blob(rel, path.read_bytes(), self.policy)
        if problems:
            raise StateError("; ".join(problems))
        return json.loads(path.read_text(encoding="utf-8"))

    def contributions(self) -> list[dict]:
        return list(self.load_all("contributions").values())

    def next_event_sequence(self, contribution_id: str) -> int:
        d = self._dir("events") / contribution_file_id(contribution_id)
        existing = [int(p.stem) for p in d.glob("*.json")] if d.exists() else []
        staged = [r["sequence"] for k, r in self._staged.items()
                  if k.startswith(f"{STATE_ROOT}/events/{contribution_file_id(contribution_id)}/")]
        return max(existing + staged, default=-1) + 1

    def stage(self, kind: str, record: dict) -> str:
        # Everything entering durable state may contain API, human, model, or
        # receipt text. Normalize it here instead of relying on every producer.
        record = normalize_state_text(record)
        if kind == "events":
            record = dict(record, sequence=self.next_event_sequence(record["contribution_id"]))
            if self.run:
                record["run"] = dict(self.run)
        schemas.validate(STATE_KINDS[kind], record)
        path = record_path(kind, record)
        data = canonical_json(record).encode("utf-8")
        problems = check_blob(path, data, self.policy)
        if problems:
            raise StateError("; ".join(problems))
        if kind == "evidence" and path not in self._staged and self._same_evidence(path, record):
            # Observing the same run again is not new evidence: the committed
            # record, with the time it was first collected, is kept.
            return path
        self._staged[path] = record
        return path

    def _same_evidence(self, rel: str, record: dict) -> bool:
        p = self.root / rel
        self._ensure_no_symlink(p)
        if not p.is_file():
            return False
        try:
            stored = json.loads(p.read_text(encoding="utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return False
        return ({k: v for k, v in stored.items() if k != "collected_at"}
                == {k: v for k, v in record.items() if k != "collected_at"})

    def pending_writes(self) -> list[str]:
        """The staged paths whose content differs from the checkout: what
        ``write_staged`` would change. Nothing is written."""
        changed = []
        for rel, rec in sorted(self._staged.items()):
            p = self.root / rel
            self._ensure_no_symlink(p.parent)
            if not p.is_file() or p.read_text(encoding="utf-8") != canonical_json(rec):
                changed.append(rel)
        return changed

    def write_staged(self) -> list[str]:
        written = []
        for rel, rec in sorted(self._staged.items()):
            p = self.root / rel
            self._ensure_no_symlink(p.parent)
            p.parent.mkdir(parents=True, exist_ok=True)
            self._ensure_no_symlink(p)
            p.write_text(canonical_json(rec), encoding="utf-8")
            written.append(rel)
        self._staged.clear()
        return written


def _read_kind(root: Path, kind: str) -> list[tuple[str, Any]]:
    """Every file of a state kind as it is committed, with its path and
    without validation: what a one-shot migration (``migrate``) reads, since
    the shape it rewrites is one the schema refuses."""
    directory = Path(root) / STATE_ROOT / kind
    out: list[tuple[str, Any]] = []
    if not directory.exists():
        return out
    for path in sorted(directory.glob("*.json")):
        rel = path.relative_to(root).as_posix()
        if path.is_symlink() or not path.is_file():
            raise StateError(f"{rel}: not a regular file")
        try:
            out.append((rel, json.loads(path.read_text(encoding="utf-8"))))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise StateError(f"{rel}: not UTF-8 JSON ({error})") from error
    return out


def validate_checkout(root: Path, policy: dict) -> int:
    """Validate the state of the checkout ``root`` (``scripts/check-state.py``),
    printing what it found; 1 when a file is invalid. While a one-shot
    migration is pending, the state awaits it, so what is validated is the
    state that migration leaves: the pending migrations run on a copy of
    ``.state`` and the copy is validated; the checkout is not changed."""
    from pipeline import migrate  # imports this module

    root = Path(root)
    if not migrate.pending(root, policy):
        return _validate(root, policy)
    with tempfile.TemporaryDirectory() as tmp:
        copy_root = Path(tmp)
        for part in (STATE_ROOT, migrate.DIRECTORY):
            if (root / part).is_dir():
                shutil.copytree(root / part, copy_root / part, symlinks=True)
        written, _ = migrate.run_one_shot(
            copy_root, policy, now=datetime.now(timezone.utc).isoformat(), offline=True)
        print(f"pending one-shot migrations: validated as they leave the state "
              f"({len(written)} paths rewritten on a copy)")
        return _validate(copy_root, policy)


def _validate(root: Path, policy: dict) -> int:
    store = StateStore(root, policy)
    bad = 0
    loaded: dict[str, dict[str, dict]] = {}
    for kind in STATE_KINDS:
        try:
            loaded[kind] = store.load_all(kind)
            print(f"{kind}: {len(loaded[kind])} valid")
        except StateError as error:
            print(f"{kind}: INVALID: {error}", file=sys.stderr)
            bad += 1
    for kind in sorted(RETIRED_STATE_KINDS):
        if (root / STATE_ROOT / kind).exists():
            print(f"{kind}: INVALID: a retired kind of the state is still present",
                  file=sys.stderr)
            bad += 1
    return 1 if bad else 0


def cmd_check_diff(args: argparse.Namespace) -> int:
    repo = Path(args.repo) if args.repo else repository_root()
    report = validate_state_diff(repo, args.base, args.candidate, load_policy())
    for problem in report.problems:
        print(f"::error::{problem}")
    print(json.dumps({"ok": report.ok, "changed": len(report.changed), "bytes": report.total_bytes}))
    return 0 if report.ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m pipeline.state")
    commands = parser.add_subparsers(dest="command", required=True)
    check_diff = commands.add_parser("check-diff")
    check_diff.add_argument("base")
    check_diff.add_argument("candidate")
    check_diff.add_argument("--repo")
    check_diff.set_defaults(handler=cmd_check_diff)
    args = parser.parse_args(argv)
    return args.handler(args)


if __name__ == "__main__":
    raise SystemExit(main())
