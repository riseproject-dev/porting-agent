# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Fresh trusted publisher workspace validation (plan sections 10.4, 14.2, 15).

The credentialed publisher never runs project code, tests, wheel payloads or
agent scripts. It reconstructs a proposal in a fresh repository created by
this module, fetched from verified repository IDs and exact commits, with all
user/system Git configuration, hooks, filters and credential helpers
disabled. It then validates the proposed commits and final tree against the
trusted base independently of what the proposal claims it changed.

This module only validates. Pushing is done by the trusted fork handler with
an exact expected-head lease (``lease_refspec``), never an unconditional force.
"""

from __future__ import annotations

import fnmatch
import os
import posixpath
import re
import subprocess
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from pipeline import output_sync
from pipeline.branches import DEV_REF, UPSTREAM_REF, valid
from pipeline.common import DEBUG_PREFIX

MAX_FILES = 300
MAX_BLOB_BYTES = 2 * 1024 * 1024
MAX_TOTAL_BYTES = 8 * 1024 * 1024
MAX_COMMITS = 50
GITLINK_MODE = "160000"

# Hard-coded, not inherited: a clean Git with nothing executable configured.
SAFE_GIT_CONFIG = [
    "-c", "core.hooksPath=/dev/null",
    "-c", "core.fsmonitor=false",
    "-c", "core.symlinks=false",
    "-c", "credential.helper=",
    "-c", "protocol.allow=never",
    "-c", "protocol.https.allow=always",
    "-c", "protocol.file.allow=never",
    "-c", "protocol.ext.allow=never",
    "-c", "transfer.fsckObjects=true",
    "-c", "fetch.fsckObjects=true",
    # The one object check downgraded: a malformed author or committer time
    # zone, which old commits of real projects carry and which is harmless.
    # ``fetch.fsck.*`` holds for a full fetch, ``fsck.*`` for ``git fsck``.
    "-c", "fetch.fsck.badTimezone=ignore",
    "-c", "fsck.badTimezone=ignore",
    "-c", "submodule.recurse=false",
    "-c", "uploadpack.allowFilter=false",
]

# Workflow content that a proposal may never introduce.
FORBIDDEN_WORKFLOW = [
    (re.compile(r"^\s*pull_request_target\s*:", re.M), "pull_request_target trigger"),
    (re.compile(r"\bpull_request_target\b"), "pull_request_target trigger"),
    (re.compile(r"permissions\s*:\s*write-all"), "permissions: write-all"),
    (re.compile(r"\$\{\{\s*github\.event\.(issue|comment|review|pull_request)\.(title|body)"),
     "interpolation of untrusted event text"),
]

# The secrets of a workflow are checked per name (``secret_problems``): an
# expression ``${{ ... }}`` names a secret only as ``secrets.NAME``. Context
# names are case-insensitive in GitHub Actions, and so are secret names.
_EXPRESSION = re.compile(r"\$\{\{(.*?)(?:\}\}|\Z)", re.S)
_SECRETS_WORD = re.compile(r"(?<![\w.-])secrets(?![\w-])", re.I)
_SECRET_NAME = re.compile(r"\s*\.\s*([A-Za-z_][A-Za-z0-9_]*)(?![\w-])")
_SECRETS_INHERIT = re.compile(r"^[ \t]*secrets[ \t]*:[ \t]*inherit\b", re.I | re.M)


def secret_references(text: str) -> tuple[Counter, Counter]:
    """The secrets ``text`` references: the count of each ``secrets.NAME`` in
    an expression, by upper-cased name and without ``GITHUB_TOKEN``, and the
    count of each other use of the ``secrets`` context (an index such as
    ``secrets['X']``, ``secrets.*``, ``toJSON(secrets)``, a bare ``secrets``,
    ``secrets: inherit``), by its expression with white space removed."""
    names: Counter = Counter()
    other: Counter = Counter()
    for expr in _EXPRESSION.finditer(text):
        body = expr.group(1)
        for word in _SECRETS_WORD.finditer(body):
            name = _SECRET_NAME.match(body, word.end())
            if name is None:
                other["".join(body.split())] += 1
            elif name.group(1).upper() != "GITHUB_TOKEN":
                names[name.group(1).upper()] += 1
    for _ in _SECRETS_INHERIT.finditer(text):
        other["secrets:inherit"] += 1
    return names, other


def secret_problems(new: str, old: str, *, debug_only: bool = False) -> list[str]:
    """Why the workflow blob ``new`` may not replace ``old`` (empty for a new
    file) for its secrets: a secret name ``old`` does not reference, or a use
    of the ``secrets`` context other than ``secrets.NAME`` that ``old`` does
    not hold as many times. A file that only ``{debug}`` commits change
    (``debug_only``) may reference no secret more often than ``old``."""
    new_names, new_other = secret_references(new)
    old_names, old_other = secret_references(old)
    problems = []
    added = sorted(set(new_names) - set(old_names))
    if added:
        problems.append("introduces new secret reference " + ", ".join(added[:5]))
    elif debug_only and new_names - old_names:
        problems.append("introduces new secret reference in a {debug} commit: "
                        + ", ".join(sorted(new_names - old_names)[:5]))
    unparsed = sorted(new_other - old_other)
    if unparsed:
        problems.append("introduces new secret reference that is not secrets.NAME: "
                        + ", ".join(unparsed[:3]))
    return problems


def safe_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "LANG", "LC_ALL", "TMPDIR")}
    env.update({
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "/bin/false",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES": "",
        "HOME": "/nonexistent",
    })
    return env


def git(repo: Path, *args: str, check: bool = True) -> str:
    return subprocess.run(["git", *SAFE_GIT_CONFIG, "-C", str(repo), *args], check=check,
                          capture_output=True, text=True, env=safe_env()).stdout


def fresh_workspace(path: Path) -> Path:
    """Initialize an empty bare repository the publisher controls."""
    path.mkdir(parents=True, exist_ok=False)
    output_sync.run(["git", *SAFE_GIT_CONFIG, "init", "--bare", "-q", str(path)], check=True,
                    env=safe_env())
    # Alternates would let a hostile object store leak in.
    alt = path / "objects" / "info" / "alternates"
    if alt.exists():
        alt.unlink()
    return path


@dataclass
class Scope:
    """Approved patch surface for one contribution (from the plan)."""
    allowed_globs: list[str]
    workflow_globs: list[str] = field(default_factory=lambda: [".github/workflows/*"])
    upstream_facing: bool = False   # True after handoff: no {debug} allowed
    history: str = "append"         # append | rewrite
    # Whether a workflow file outside ``allowed_globs`` is admitted when only
    # ``{debug}`` commits change it (``debug_workflow_paths``). Never on an
    # upstream-facing branch.
    debug_workflows: bool = False


@dataclass
class Report:
    problems: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)
    touches_workflows: bool = False
    final_tree: str | None = None
    commits: list[dict] = field(default_factory=list)
    # The workflow files outside the scope that only ``{debug}`` commits change.
    debug_only: list[str] = field(default_factory=list)
    # The submodules whose commit the candidate moves: ``path``, ``url`` (as
    # ``.gitmodules`` records it at the base) and the new ``commit``. Where
    # each submodule commit of the series comes from is read by the check
    # after the push (``fork_push.gitlink_problems``).
    gitlinks: list[dict] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems


def _bad_path(p: str) -> str | None:
    parts = p.split("/")
    if p.startswith("/") or any(x in ("", ".", "..") for x in parts):
        return "path traversal or empty component"
    if any(x.lower() == ".git" for x in parts):
        return ".git path component"
    if any(ord(c) < 32 for c in p) or "\\" in p:
        return "control character or backslash in path"
    return None


def validate_update(repo: Path, *, base: str, expected_head: str, candidate: str,
                    scope: Scope) -> Report:
    """Validate ``candidate`` as the new head of the published branch.

    * ``append``: ``expected_head`` must be an ancestor (fast-forward).
    * ``rewrite``: allowed history rewrite; ``base`` must be an ancestor and
      the push uses an exact lease on ``expected_head``.
    Final-tree checks compare ``base`` (trusted upstream base) to
    ``candidate`` so the whole contribution is in scope, not just the delta.
    """
    rep = Report()

    def is_ancestor(a: str, b: str) -> bool:
        return output_sync.run(["git", *SAFE_GIT_CONFIG, "-C", str(repo), "merge-base",
                                "--is-ancestor", a, b], env=safe_env()).returncode == 0

    if scope.history == "append" and not is_ancestor(expected_head, candidate):
        rep.problems.append("append requested but candidate does not descend from the expected head")
    if not is_ancestor(base, candidate):
        rep.problems.append("candidate does not descend from the approved upstream base")
    if scope.history not in ("append", "rewrite"):
        rep.problems.append(f"unknown history mode {scope.history}")

    revs = git(repo, "rev-list", "--reverse", "--parents", f"{base}..{candidate}").split("\n")
    revs = [r.split() for r in revs if r]
    if len(revs) > MAX_COMMITS:
        rep.problems.append(f"{len(revs)} commits exceeds {MAX_COMMITS}")
    for r in revs:
        sha, parents = r[0], r[1:]
        if len(parents) != 1:
            rep.problems.append(f"{sha[:12]}: merge or root commits are not permitted")
        subject = git(repo, "log", "-1", "--format=%s", sha).strip()
        rep.commits.append({"sha": sha, "subject": subject})
        if subject.startswith(DEBUG_PREFIX) and scope.upstream_facing:
            rep.problems.append(f"{sha[:12]}: {DEBUG_PREFIX} commit on an upstream-facing branch")

    raw = git(repo, "diff-tree", "-r", "-z", "--no-renames", base, candidate)
    fields = raw.split("\0")
    debug_admitted = (debug_workflow_paths(repo, base, candidate, scope.workflow_globs)
                      if scope.debug_workflows and not scope.upstream_facing else None)
    total = 0
    seen: dict[str, str] = {}
    submodules: dict[str, str] | None = None
    i = 0
    while i < len(fields) - 1:
        meta, path = fields[i], fields[i + 1]
        i += 2
        old_mode, new_mode, _o, new_sha, status = meta.lstrip(":").split()
        rep.changed.append(path)
        why = _bad_path(path)
        if why:
            rep.problems.append(f"{path}: {why}")
            continue
        if not any(fnmatch.fnmatchcase(path, g) for g in scope.allowed_globs):
            if debug_admitted is not None and debug_admitted(path):
                rep.debug_only.append(path)
            else:
                rep.problems.append(f"{path}: outside the approved patch surface")
        if any(fnmatch.fnmatchcase(path, g) for g in scope.workflow_globs):
            rep.touches_workflows = True
        if GITLINK_MODE in (old_mode, new_mode):
            # Only an existing submodule may move to another commit: the
            # path is a gitlink at the base and at the candidate, and
            # ``.gitmodules`` is unchanged (checked below), so its URL is
            # the base's. Adding, removing or retyping one is refused.
            if status == "M" and old_mode == new_mode:
                if submodules is None:
                    submodules = submodule_urls(repo, base)
                url = submodules.get(path)
                if url is None:
                    rep.problems.append(f"{path}: submodule has no .gitmodules entry at the base")
                else:
                    rep.gitlinks.append({"path": path, "url": url, "commit": new_sha})
            else:
                rep.problems.append(f"{path}: adding, removing or retyping a submodule "
                                    "(gitlink) is not permitted")
            continue
        if status == "D":
            continue
        if new_mode == "120000":
            rep.problems.append(f"{path}: symlink not permitted")
            continue
        if new_mode == "100755" and old_mode != "100755":
            rep.problems.append(f"{path}: new executable file mode needs explicit scope")
        size = int(git(repo, "cat-file", "-s", new_sha).strip())
        total += size
        if size > MAX_BLOB_BYTES:
            rep.problems.append(f"{path}: {size} bytes is too large")
        if any(fnmatch.fnmatchcase(path, g) for g in scope.workflow_globs) and size <= MAX_BLOB_BYTES:
            text = git(repo, "cat-file", "blob", new_sha)
            old = "" if status == "A" else git(repo, "cat-file", "blob", f"{base}:{path}")
            for pat, what in FORBIDDEN_WORKFLOW:
                if pat.search(text) and not pat.search(old):
                    rep.problems.append(f"{path}: introduces {what}")
            rep.problems.extend(f"{path}: {why}" for why in secret_problems(
                text, old, debug_only=path in rep.debug_only))
    if len(rep.changed) > MAX_FILES:
        rep.problems.append(f"{len(rep.changed)} files exceeds {MAX_FILES}")
    if total > MAX_TOTAL_BYTES:
        rep.problems.append(f"{total} bytes of changed content exceeds the limit")
    for n in filter(None, git(repo, "ls-tree", "-r", "-z", "--name-only", candidate).split("\0")):
        k = n.casefold()
        if k in seen and seen[k] != n:
            rep.problems.append(f"{n}: case-insensitive collision with {seen[k]}")
        seen[k] = n
    if ".gitmodules" in rep.changed:
        rep.problems.append(".gitmodules change not permitted")
    rep.final_tree = git(repo, "rev-parse", f"{candidate}^{{tree}}").strip()
    return rep


def submodule_urls(repo: Path, rev: str) -> dict[str, str]:
    """The URL of each submodule ``.gitmodules`` records at ``rev``, by its
    path: read as data from the blob, with no include followed and nothing
    fetched. Empty without a ``.gitmodules``; a file git cannot parse
    records none."""
    if not git(repo, "ls-tree", "--name-only", rev, "--", ".gitmodules").strip():
        return {}
    p = subprocess.run(["git", *SAFE_GIT_CONFIG, "-C", str(repo), "config", "--no-includes",
                        "--blob", f"{rev}:.gitmodules", "-z", "--get-regexp",
                        r"^submodule\..*\.(path|url)$"],
                       capture_output=True, text=True, env=safe_env())
    if p.returncode:
        return {}
    names: dict[str, dict[str, str]] = {}
    for entry in filter(None, p.stdout.split("\0")):
        key, _, value = entry.partition("\n")
        name, _, item = key[len("submodule."):].rpartition(".")
        names.setdefault(name, {})[item] = value
    return {v["path"]: v["url"] for v in names.values() if v.get("path") and v.get("url")}


def series_gitlinks(repo: Path, base: str, head: str) -> list[tuple[str, str]]:
    """Each ``(path, commit)`` a commit of ``base..head`` sets a gitlink to,
    in order and without repeats: the submodule commits the series records,
    its intermediate commits included, which a check of the net change
    alone would not see."""
    out: list[tuple[str, str]] = []
    for sha in filter(None, git(repo, "rev-list", "--reverse", "--no-merges",
                                f"{base}..{head}").split()):
        fields = git(repo, "diff-tree", "-r", "-z", "--no-renames", "--no-commit-id",
                     f"{sha}^", sha).split("\0")
        for i in range(0, len(fields) - 1, 2):
            _old_mode, new_mode, _o, new_sha, _status = fields[i].lstrip(":").split()
            if new_mode == GITLINK_MODE and (fields[i + 1], new_sha) not in out:
                out.append((fields[i + 1], new_sha))
    return out


_REPO_PART = re.compile(r"[A-Za-z0-9_.-]+")


def submodule_repository(url: str, superproject: str) -> str | None:
    """The GitHub repository ``owner/name`` of a submodule ``url``: an
    ``https://github.com/<owner>/<name>`` URL, or one relative to the
    superproject ``owner/name`` (``../<name>.git``), as git resolves it.
    ``None`` for any other URL (another host or protocol, credentials, a
    port, a path that is not one repository)."""
    if url.startswith(("./", "../")):
        path = posixpath.normpath(posixpath.join("/" + superproject, url)).lstrip("/")
    else:
        match = re.fullmatch(r"https://github\.com/([^?#@:]+?)/?", url)
        if not match:
            return None
        path = match.group(1)
    if path.endswith(".git"):
        path = path[:-4]
    parts = path.split("/")
    if len(parts) != 2 or any(p in (".", "..") or not _REPO_PART.fullmatch(p) for p in parts):
        return None
    return path


def debug_workflow_paths(repo: Path, base: str, head: str, workflow_globs: list[str]):
    """The predicate of the workflow files a ``{debug}`` commit of
    ``base..head`` may change outside the approved scope: a path that one of
    ``workflow_globs`` matches and that no commit of ``base..head`` whose
    subject does not start with ``{debug}`` changes. A ``{debug}`` commit
    adjusts the fork's CI only (it disables the jobs that got no runner, say)
    and is dropped at submission, so the series that goes upstream never
    carries such a path. Workflow content is checked like any other
    (``FORBIDDEN_WORKFLOW``, ``secret_problems``), and such a file may
    reference no secret more often than at ``base``."""
    touched: set[str] = set()
    for line in git(repo, "log", "--format=%H%x00%s", f"{base}..{head}").splitlines():
        sha, subject = line.split("\0", 1)
        if subject.startswith(DEBUG_PREFIX):
            continue
        names = git(repo, "diff-tree", "--no-commit-id", "--no-renames", "-r", "-z",
                    "--name-only", "--root", sha)
        touched.update(n for n in names.split("\0") if n)

    def admitted(path: str) -> bool:
        return path not in touched and any(fnmatch.fnmatchcase(path, g) for g in workflow_globs)
    return admitted


def debug_commits(repo: Path, base: str, head: str) -> list[dict]:
    out = []
    for line in git(repo, "log", "--reverse", "--format=%H%x00%s", f"{base}..{head}").splitlines():
        sha, subject = line.split("\0", 1)
        if subject.startswith(DEBUG_PREFIX):
            out.append({"sha": sha, "subject": subject})
    return out


def lease_refspec(candidate: str, expected_head: str | None, ref: str = DEV_REF) -> list[str]:
    """Arguments for the exact-head leased push of ``riscv64-dev`` (the
    development branch, and in upstream review the revisions of ``riscv64``)
    or of ``riscv64`` by the handoff. Only ``riscv64`` may be created: an
    ``expected_head`` of ``None`` leases that the branch does not exist."""
    if not valid(ref):
        raise ValueError(f"only {DEV_REF} and {UPSTREAM_REF} may be published")
    if expected_head is None and ref != UPSTREAM_REF:
        raise ValueError(f"{ref} is never created by a publication")
    if not re.fullmatch(r"[0-9a-f]{40}", candidate) or (
            expected_head is not None and not re.fullmatch(r"[0-9a-f]{40}", expected_head)):
        raise ValueError("lease needs full SHAs")
    return [f"--force-with-lease=refs/heads/{ref}:{expected_head or ''}",
            f"{candidate}:refs/heads/{ref}"]
