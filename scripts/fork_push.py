# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The push of a worker run's own commits to its fork, and the checks made
after it.

The worker commits its patch in its checkout of the fork and delivers the
commits as a git bundle (``porting-out/series.bundle``) with its proposal,
which names the head it delivers (``head``). A job of the same worker run
pushes exactly that commit, so the head on the branch is the head the Result
names, and the controller accepts the Result by reading the branch head and
comparing (``tick.fold_patch_result``).

Three steps, each its own command of the worker run's ``push`` job:

1. ``prepare`` (no token): the static checks of the proposal against the
   trusted task and record (``check_proposal``), the final check of the
   record (``lifecycle.publication_check``) against the branch head read
   right now, and the unbundling of the commits into a fresh bare repository
   this module creates, with the fork's expected head and the upstream base
   fetched by exact SHA. It reports whether the commits change workflow
   files, so the token is minted with ``workflows: write`` only then. A
   ``read_only`` policy pushes nothing.
2. ``push`` (a token for exactly this fork, ``contents: write``): creates
   each commit of the series again through the Git Data API of the fork
   (``sign_series``), so that GitHub signs it under the App's identity, and
   pushes the signed head with a lease on the expected head
   (``publisher.lease_refspec``), then reads the branch back. The signed
   series is the delivered one commit for commit (tree, message, parent);
   only the author and committer, their dates, and the signature differ, so
   its head is the head the outcome names (``head``), next to the delivered
   one (``series_head``). Nothing is recorded as an operation: the branch
   head is the receipt, and the controller reads it again.
3. ``check`` (no token): the checks that remain run on the delivered
   commits, which hold exactly what the signed ones hold:
   the worker gate (the review loop and its reviewer launches, no open P0
   finding, the riscv64 reproduction, the commit rules and the series
   requirements, ``worker_gate.validate``), the mbox the gate and the
   reviewers read holds exactly the pushed commits, message and diff
   (``series_problem``), and the pushed series against the admitted scope
   (``publisher.validate_update``), with each commit a submodule is moved
   to by a commit of the series on a branch or tag of the repository
   ``.gitmodules`` names at the base (``gitlink_problems``). A failure does not undo the push: the
   controller records the head and returns the contribution to
   ``fix_needed`` (``reject_pushed_patch``).

A branch that is already at a signed image of the delivered head
(``signed_image_problem``) is a push that landed: ``prepare`` accepts it
and ``push`` reads the branch before it signs and pushes nothing. The workflow uses only the first attempt of a run
(``run_result``), so a re-run of the job does nothing; a push that landed is
recovered by the controller, which reads the branch itself whatever this job
reports.

The git helpers (``_git``, ``_auth_env``, ``_url``, ``rebuild``) are shared
with the trusted handoff and submission checks, which rebuild a reviewed
series from an mbox, and the signing (``GitData``, ``sign_series``,
``signed_image_problem``) with the build of the upstream branch.
"""

from __future__ import annotations

import argparse
import base64
import fnmatch
import json
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Callable

from pipeline import lifecycle, publisher, schemas
from pipeline.common import (
    APP_COMMIT_EMAIL,
    APP_COMMIT_NAME,
    DEBUG_WORKFLOW_GLOBS,
    FORK_ORG,
    SCOPE_PATHS_MAX,
    load_policy,
    scope_covers,
    validate_scope_paths,
)
from pipeline.tasks import task_identity

MAX_MBOX_BYTES = 4 * 1024 * 1024
MAX_BUNDLE_BYTES = 4 * 1024 * 1024
_SHA = re.compile(r"^[0-9a-f]{40}$")
WORKFLOW_GLOB = ".github/workflows/*"


class PushRejected(RuntimeError):
    """The proposal must not be pushed. Not retried."""


class PushInfraError(RuntimeError):
    """Transient infrastructure failure (network, token, API, git transport)."""


def _git(repo: Path, *args: str, check: bool = True, input: bytes | None = None,
         extra_config: list[str] | None = None, env: dict | None = None) -> subprocess.CompletedProcess:
    e = publisher.safe_env()
    e.update({"GIT_AUTHOR_NAME": APP_COMMIT_NAME, "GIT_AUTHOR_EMAIL": APP_COMMIT_EMAIL,
              "GIT_COMMITTER_NAME": APP_COMMIT_NAME, "GIT_COMMITTER_EMAIL": APP_COMMIT_EMAIL})
    e.update(env or {})
    return subprocess.run(["git", *publisher.SAFE_GIT_CONFIG, *TEST_EXTRA_CONFIG, *(extra_config or []),
                           "-C", str(repo), *args],
                          check=check, capture_output=True, input=input, env=e)


def _auth_env(token: str | None) -> dict[str, str]:
    """The token for git as configuration in the environment of the git
    process (``GIT_CONFIG_COUNT``), never on its command line, where any
    process of the runner could read it."""
    if not token:
        return {}
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
            "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {basic}"}


# Tests replace these two to use local file:// remotes; production is HTTPS only.
URL_TEMPLATE = "https://github.com/{}.git"
TEST_EXTRA_CONFIG: list[str] = []


def _url(full_name: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", full_name):
        raise PushRejected(f"invalid repository name {full_name!r}")
    return URL_TEMPLATE.format(full_name)


def _rewrite_app_identity(repo: Path, start: str, head: str) -> str:
    """Recreate a linear series with the App as author and committer."""
    commits = [sha for sha in _git(repo, "rev-list", "--reverse", f"{start}..{head}").stdout.decode().splitlines() if sha]
    parent = start
    for old in commits:
        tree = _git(repo, "rev-parse", f"{old}^{{tree}}").stdout.decode().strip()
        message = _git(repo, "show", "-s", "--format=%B", old).stdout
        dates = {"GIT_AUTHOR_DATE": _git(repo, "show", "-s", "--format=%aI", old).stdout.decode().strip(),
                 "GIT_COMMITTER_DATE": _git(repo, "show", "-s", "--format=%cI", old).stdout.decode().strip()}
        parent = _git(repo, "commit-tree", tree, "-p", parent, input=message, env=dates).stdout.decode().strip()
    return parent


# --------------------------------------------------------------------------
# Signed commits: the Git Data API of the fork
#
# GitHub signs a commit that an App creates through the Git Data API with no
# author, committer, or signature of its own, and shows it as verified. A
# series is published signed by creating each of its commits again there, on
# the trees it already has, and pushing the signed head under the lease: the
# signed commits are rebuilt locally from the payload and the signature
# GitHub returns, byte for byte, so git pushes them as it pushes any commit.

API_URL = "https://api.github.com"
_KINDS = ("blobs", "trees", "commits")


class SigningError(PushInfraError):
    """A signed commit could not be created, or GitHub returned another one
    than the series asked for: nothing was pushed."""


def _api_request(method: str, path: str, token: str | None, body: dict | None) -> dict:
    """One call of the GitHub REST API with the fork token."""
    import urllib.error
    import urllib.request

    from pipeline import collect

    if method != "GET":
        collect.write(method, path)
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(API_URL + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310
            return json.loads(response.read() or b"null")
    except (urllib.error.URLError, OSError, ValueError) as error:
        raise SigningError(f"{method} {path}: {str(error)[:300]}") from None


# Tests replace this with a fake of the Git Data API on their local remotes.
API_REQUEST: Callable[[str, str, str | None, dict | None], dict] = _api_request


class GitData:
    """The Git Data API of one fork, with the one token of the push."""

    def __init__(self, fork: str, token: str | None):
        _url(fork)  # the same name check as a git remote
        self.fork, self.token = fork, token

    def create(self, kind: str, body: dict) -> dict:
        if kind not in _KINDS:
            raise ValueError(f"unsupported Git Data object {kind!r}")
        out = API_REQUEST("POST", f"/repos/{self.fork}/git/{kind}", self.token, body)
        if not isinstance(out, dict) or not _SHA.match(str(out.get("sha") or "")):
            raise SigningError(f"creating a {kind[:-1]} returned no object")
        return out

    def commit(self, sha: str) -> dict:
        out = API_REQUEST("GET", f"/repos/{self.fork}/git/commits/{sha}", self.token, None)
        if not isinstance(out, dict) or out.get("sha") != sha:
            raise SigningError(f"commit {sha[:12]} cannot be read back")
        return out


def _commit_parts(work: Path, sha: str) -> tuple[list[tuple[bytes, bytes]], bytes]:
    """The headers of commit ``sha`` (name and value, continuation lines
    joined) and its message, as the object holds them."""
    raw = _git(work, "cat-file", "commit", sha).stdout
    head, _, message = raw.partition(b"\n\n")
    headers: list[tuple[bytes, bytes]] = []
    for line in head.split(b"\n"):
        if line.startswith(b" ") and headers:
            headers[-1] = (headers[-1][0], headers[-1][1] + b"\n" + line[1:])
        else:
            name, _, value = line.partition(b" ")
            headers.append((name, value))
    return headers, message


def _identity(value: bytes) -> bytes:
    """``Name <email>`` of an author or committer header, without its date."""
    return value.rsplit(b" ", 2)[0]


APP_IDENTITY = f"{APP_COMMIT_NAME} <{APP_COMMIT_EMAIL}>".encode()


def signed_commit_problem(work: Path, sha: str, *, parent: str, tree: str,
                          message: bytes) -> str | None:
    """Why commit ``sha`` is not a signed image of a commit with ``tree``
    and ``message`` on ``parent``, or ``None``: it has exactly that tree,
    that one parent, that message (trailing newlines aside), the App as its
    author, and a signature."""
    headers, own = _commit_parts(work, sha)
    values: dict[bytes, list[bytes]] = {}
    for name, value in headers:
        values.setdefault(name, []).append(value)
    if values.get(b"tree") != [tree.encode()]:
        return f"commit {sha[:12]} does not have the tree {tree[:12]}"
    if values.get(b"parent") != [parent.encode()]:
        return f"commit {sha[:12]} is not on {parent[:12]} alone"
    if own.rstrip(b"\n") != message.rstrip(b"\n"):
        return f"commit {sha[:12]} does not have the message of the series"
    if [_identity(v) for v in values.get(b"author", [])] != [APP_IDENTITY]:
        return f"commit {sha[:12]} is not authored by {APP_COMMIT_NAME}"
    if not (values.get(b"gpgsig") or values.get(b"gpgsig-sha256")):
        return f"commit {sha[:12]} is not signed"
    return None


def signed_image_problem(work: Path, *, start: str, image: str, head: str) -> str | None:
    """Why ``image`` is not the series ``start..head`` signed, or ``None``:
    one commit of ``image`` on ``start`` for each commit of the series, in
    order, each a signed image of its commit (``signed_commit_problem``).
    Both must be in ``work``."""
    series = [s for s in _git(work, "rev-list", "--reverse", f"{start}..{head}")
              .stdout.decode().split() if s]
    images = [s for s in _git(work, "rev-list", "--reverse", f"{start}..{image}")
              .stdout.decode().split() if s]
    if len(images) != len(series) or not _ancestor(work, start, image):
        return f"{image[:12]} does not hold one commit on {start[:12]} for each commit of the series"
    parent = start
    for own, signed in zip(series, images):
        problem = signed_commit_problem(
            work, signed, parent=parent,
            tree=_git(work, "rev-parse", f"{own}^{{tree}}").stdout.decode().strip(),
            message=_commit_parts(work, own)[1])
        if problem:
            return problem
        parent = signed
    return None


def _raw_signed(commit: dict) -> bytes:
    """The object of a commit GitHub signed, from the payload and the
    signature it returns: the signature is the ``gpgsig`` header after the
    other headers, each of its lines continued with a space, its own last
    newline included."""
    verification = commit.get("verification") or {}
    payload, signature = verification.get("payload"), verification.get("signature")
    if not verification.get("verified") or not isinstance(payload, str) \
            or not isinstance(signature, str) or "\n\n" not in payload:
        raise SigningError(f"commit {str(commit.get('sha'))[:12]} is not signed: "
                           f"{str(verification.get('reason'))[:100]}")
    head, _, message = payload.partition("\n\n")
    return (head + "\ngpgsig " + signature.replace("\n", "\n ") + "\n\n" + message).encode()


def _tree_entries(work: Path, old: str, new: str) -> list[tuple[str, str, str, str | None]]:
    """The paths commit ``new`` changes from ``old``: path, old mode, new
    mode, and new object (``None`` when the path is deleted)."""
    fields = _git(work, "diff-tree", "-r", "-z", "--no-renames", old, new).stdout \
        .decode("utf-8", "surrogateescape").split("\0")
    out = []
    for i in range(0, len(fields) - 1, 2):
        old_mode, new_mode, _old, new_sha, status = fields[i].lstrip(":").split()
        out.append((fields[i + 1], old_mode, new_mode, None if status == "D" else new_sha))
    return out


def sign_series(work: Path, api: GitData, *, start: str, head: str) -> str:
    """Create every commit of ``start..head`` again on the fork through the
    Git Data API, in order, on ``start``, and return the signed head, whose
    objects are then in ``work``. Each blob the series changes that ``work``
    holds is uploaded, each tree is created from its parent's with the
    changed entries and must come back as the series' tree, and each commit
    is created with the series' message and no author or committer, so
    GitHub signs it. The signed commit is rebuilt in ``work`` from what
    GitHub returns and must hash to the SHA GitHub gave it, and be a signed
    image of its commit (``signed_commit_problem``).

    Raises ``PushRejected`` for a series that cannot be signed (a merge, a
    message that is not UTF-8) and ``SigningError`` for a call that failed
    or returned something else."""
    commits = [s for s in _git(work, "rev-list", "--reverse", f"{start}..{head}")
               .stdout.decode().split() if s]
    local, signed = start, start
    for sha in commits:
        parents = _git(work, "rev-parse", f"{sha}^@").stdout.decode().split()
        if parents != [local]:
            raise PushRejected(f"commit {sha[:12]} is not on {local[:12]} alone")
        tree = _git(work, "rev-parse", f"{sha}^{{tree}}").stdout.decode().strip()
        entries = []
        for path, old_mode, new_mode, obj in _tree_entries(work, local, sha):
            if obj is None:
                kind = "commit" if old_mode == "160000" else "blob"
                entries.append({"path": path, "mode": old_mode, "type": kind, "sha": None})
                continue
            if new_mode == "160000":
                entries.append({"path": path, "mode": new_mode, "type": "commit", "sha": obj})
                continue
            # A blob `work` does not hold is one of a fetched tree, which the
            # fork has; every other one is uploaded.
            if not _git(work, "cat-file", "-e", obj, check=False).returncode:
                content = _git(work, "cat-file", "blob", obj).stdout
                blob = api.create("blobs", {"content": base64.b64encode(content).decode(),
                                            "encoding": "base64"})
                if blob["sha"] != obj:
                    raise SigningError(f"the blob of {path} came back as {blob['sha'][:12]}")
            entries.append({"path": path, "mode": new_mode, "type": "blob", "sha": obj})
        if entries:
            base_tree = _git(work, "rev-parse", f"{local}^{{tree}}").stdout.decode().strip()
            made = api.create("trees", {"base_tree": base_tree, "tree": entries})["sha"]
            if made != tree:
                raise SigningError(f"the tree of {sha[:12]} came back as {made[:12]}")
        message = _commit_parts(work, sha)[1]
        try:
            text = message.decode("utf-8")
        except UnicodeDecodeError:
            raise PushRejected(f"the message of commit {sha[:12]} is not UTF-8") from None
        created = api.create("commits", {"message": text, "tree": tree, "parents": [signed]})
        commit = api.commit(created["sha"])
        rebuilt = _git(work, "hash-object", "-t", "commit", "-w", "--stdin",
                       input=_raw_signed(commit)).stdout.decode().strip()
        if rebuilt != created["sha"]:
            raise SigningError(f"the signed commit {created['sha'][:12]} cannot be rebuilt "
                               "from what GitHub returned")
        problem = signed_commit_problem(work, rebuilt, parent=signed, tree=tree, message=message)
        if problem:
            raise SigningError(problem)
        local, signed = sha, rebuilt
    return signed


# A blobless fetch checks its objects without the ``fetch.fsck.<msg-id>``
# severities (fetch-pack passes none to index-pack for a promisor pack), so
# ``_fetch`` checks them with ``git fsck --strict`` after the fetch, which
# applies the ``fsck.<msg-id>`` exceptions of ``publisher.SAFE_GIT_CONFIG``.
UNCHECKED_FETCH = ["-c", "transfer.fsckObjects=false", "-c", "fetch.fsckObjects=false"]


def _fetch(work: Path, url: str, sha: str, auth: dict) -> None:
    p = _git(work, "fetch", "--quiet", "--no-tags", "--filter=blob:none", url, sha, check=False,
             env=auth, extra_config=UNCHECKED_FETCH)
    if p.returncode:
        err = p.stderr.decode()[-300:]
        # A SHA the remote does not have is a stale or invalid proposal;
        # anything else (auth, network, 5xx) is infrastructure.
        if "not our ref" in err or "unadvertised object" in err or "couldn't find remote ref" in err:
            raise PushRejected(f"commit {sha[:12]} not on the remote: {err}")
        raise PushInfraError(f"could not fetch {sha[:12]}: {err}")
    p = _git(work, "fsck", "--strict", "--no-dangling", "--no-progress", check=False)
    if p.returncode:
        err = p.stderr.decode()[-300:]
        raise PushInfraError(f"the objects fetched for {sha[:12]} fail fsck: {err}")


def rebuild(work: Path, *, fork: str, upstream: str, expected_head: str, base_sha: str, mbox: bytes,
            operation: str, read_token: str | None = None) -> str:
    """Fetch exact commits into a fresh repository and apply an mbox series
    with ``git am`` (the trusted handoff and submission checks rebuild a
    reviewed series this way). Returns the head it built."""
    if not (_SHA.match(expected_head) and _SHA.match(base_sha)):
        raise PushRejected("expected head and base must be full SHAs")
    if len(mbox) > MAX_MBOX_BYTES:
        raise PushRejected("patch series too large")
    if not mbox.strip() and operation != "rewrite":
        raise PushRejected("an empty series is only valid for a rewrite (removal of all commits)")
    if b"\nGIT binary patch\n" in mbox:
        raise PushRejected("binary patches are not accepted")
    publisher.fresh_workspace(work)
    auth = _auth_env(read_token)
    for url, sha in ((_url(fork), expected_head), (_url(upstream), base_sha)):
        _fetch(work, url, sha, auth)
    start = expected_head if operation == "append" else base_sha
    # git am needs a work tree; use a private one inside the workspace.
    wt = work / "wt"
    _git(work, "worktree", "add", "--quiet", "--detach", str(wt), start)
    if not mbox.strip():
        return _git(wt, "rev-parse", "HEAD").stdout.decode().strip()
    p = _git(wt, "am", "--quiet", "--keep-cr", "--no-3way", "--committer-date-is-author-date",
             input=mbox, check=False,
             extra_config=["-c", "am.threeWay=false", "-c", "apply.whitespace=nowarn"])
    if p.returncode:
        _git(wt, "am", "--abort", check=False)
        raise PushRejected(f"series does not apply on {start[:12]}: {p.stderr.decode()[-400:]}")
    applied = _git(wt, "rev-parse", "HEAD").stdout.decode().strip()
    return _rewrite_app_identity(wt, start, applied)


def check_proposal(proposal: dict, record: dict, task: dict, *, allow_no_change: bool = False) -> None:
    """Static checks before any network access."""
    schemas.validate("proposal", proposal)
    if proposal["contribution_id"] != record["contribution_id"] or task["contribution_id"] != record["contribution_id"]:
        raise PushRejected("proposal/task/record contribution mismatch")
    if proposal["expected_revision"] != task["revision"] or proposal["expected_head"] != task["expected_head"]:
        raise PushRejected("proposal does not answer the admitted task (revision/head)")
    if proposal.get("ref") != task.get("ref"):
        raise PushRejected("proposal ref does not match the task")
    if task.get("task") in ("development_repair", "upstream_revision"):
        missing_reasons = set(task.get("reason_ids") or []) - set(proposal.get("reason_ids") or [])
        if missing_reasons:
            raise PushRejected(f"repair proposal did not acknowledge required evidence: {sorted(missing_reasons)}")
        required_feedback = {
            int(item["id"])
            for evidence in (task.get("context") or {}).get("reason_evidence") or []
            if evidence.get("kind") == "human_relay"
            for key in ("reviews", "comments", "conversation_comments")
            for item in ((evidence.get("data") or {}).get(key) or [])
            if item.get("id")
        }
        response_ids = [int(item["comment_id"]) for item in proposal.get("feedback_responses") or []]
        if len(response_ids) != len(set(response_ids)):
            raise PushRejected("repair proposal contains duplicate feedback responses")
        missing_feedback = required_feedback - set(response_ids)
        if missing_feedback:
            raise PushRejected(f"repair proposal did not describe responses for feedback: {sorted(missing_feedback)}")
    fork = (record.get("fork") or {}).get("name") or ""
    if not fork.startswith(FORK_ORG + "/") or task["fork"] != fork:
        raise PushRejected("task fork is not the recorded contribution fork")
    if proposal["outcome"] == "no_change" and allow_no_change:
        return
    if proposal["outcome"] != "patch" or proposal["operation"] == "none":
        raise PushRejected(f"nothing to push (outcome {proposal['outcome']})")
    if proposal["operation"] not in task["allowed_operations"]:
        raise PushRejected(f"operation {proposal['operation']} not allowed for this task")
    if task.get("fork_repository_id") != record["fork"].get("repository_id") or not record["fork"].get("repository_id"):
        raise PushRejected("task fork repository ID is not the approved one")
    if proposal.get("fork_repository_id") not in (None, record["fork"]["repository_id"]):
        raise PushRejected("proposal names another fork")
    expected_base = task["expected_head"] if proposal["operation"] == "append" else record["upstream"]["base_sha"]
    if proposal.get("reconstruction_base") != expected_base:
        start = "expected_head" if proposal["operation"] == "append" else "base_sha"
        raise PushRejected(
            f"the proposal's series base is not the trusted one for this operation: "
            f"reconstruction_base must be the task's {start} ({expected_base}) for {proposal['operation']}")
    if not _SHA.match(str(proposal.get("head") or "")):
        raise PushRejected("the proposal names no head commit to push")


def _start(proposal: dict, task: dict, record: dict) -> str:
    """The commit the series starts from: the expected head for an append,
    the upstream base for a rewrite."""
    return task["expected_head"] if proposal["operation"] == "append" else record["upstream"]["base_sha"]


def _ancestor(work: Path, a: str, b: str) -> bool:
    return _git(work, "merge-base", "--is-ancestor", a, b, check=False).returncode == 0


def _paths(work: Path, a: str, b: str) -> list[str]:
    return [p for p in _git(work, "diff", "--name-only", "--no-renames", a, b)
            .stdout.decode().splitlines() if p]


def touches_workflows(work: Path, start: str, expected_head: str, head: str) -> bool:
    """Whether pushing ``head`` over ``expected_head`` creates, changes or
    deletes a workflow file: in the net change, or in any commit of the
    series from ``start``, which GitHub checks commit by commit."""
    if any(fnmatch.fnmatchcase(p, WORKFLOW_GLOB) for p in _paths(work, expected_head, head)):
        return True
    for sha in _git(work, "rev-list", f"{start}..{head}").stdout.decode().split():
        names = _git(work, "diff-tree", "--no-commit-id", "-r", "--name-only", "--root", sha)
        if any(fnmatch.fnmatchcase(p, WORKFLOW_GLOB) for p in names.stdout.decode().split()):
            return True
    return False


def prepare(*, record: dict, task: dict, proposal: dict, bundle: Path | None, work: Path,
            fork_lookup: Callable[[str], dict], observe_head: Callable[[], str | None],
            read_token: str | None = None, policy: dict | None = None) -> dict:
    """Run before any write token exists. Decides whether the run pushes and
    returns the single fork name to mint a token for, taken from the trusted
    task and confirmed against the fork's current repository ID and org,
    with the commit to push unbundled into ``work``.

    ``status`` is ``push``, or, with ``push`` false: ``no_change`` (the
    repair worker reports a failure not caused by the patch), ``rejected``
    (``failure_class`` ``validation`` for a proposal that cannot be pushed,
    ``stale`` when the record or the branch moved, or the policy is
    ``read_only``), or ``infra_error``.

    A branch that is already at the head the proposal names is this Result's
    own push, landed by an earlier run of this job: it passes the final check
    as the expected head would (``already_pushed``), and ``push`` pushes
    nothing."""
    def refuse(status: str, reason: str, failure_class: str | None) -> dict:
        return {"push": False, "status": status, "reason": reason[:2000], "fork_name": "",
                "failure_class": failure_class, "workflows": False}
    try:
        check_proposal(proposal, record, task, allow_no_change=True)
    except (PushRejected, schemas.SchemaError) as e:
        return refuse("rejected", str(e), "validation")
    if proposal["outcome"] == "no_change":
        return refuse("no_change", str(proposal.get("diagnosis") or ""), None)
    if (policy or {}).get("read_only"):
        return refuse("rejected", "policy is read-only; nothing is pushed", "stale")
    try:
        repo = fork_lookup(task["fork"])
    except Exception as e:
        return refuse("infra_error", f"could not read the fork: {e}", "infrastructure")
    if repo.get("id") != record["fork"]["repository_id"] \
            or not repo.get("full_name", "").startswith(FORK_ORG + "/"):
        return refuse("rejected", "fork repository identity changed", "stale")
    if repo.get("archived"):
        return refuse("rejected", "fork is archived", "stale")
    generation, task_key = task_identity(task)
    if generation is None:
        return refuse("rejected", "the task names no task identity", "stale")
    try:
        observed = observe_head()
    except Exception as e:
        return refuse("infra_error", f"could not read the fork head: {e}", "infrastructure")
    expected = task["expected_head"]
    head = proposal["head"]
    already = observed == head and head != expected
    # A branch at another head may hold this Result's signed push, landed
    # by an earlier run of this job: it is checked once the series is here.
    maybe_signed = observed is not None and observed not in (expected, head)

    def final_check(observed_head: str | None) -> str | None:
        return lifecycle.publication_check(record, expected_revision=task["revision"],
                                           expected_head=expected, observed_head=observed_head,
                                           ref=task.get("ref"), repository=task["fork"],
                                           expected_generation=generation, task_key=task_key)
    moved = final_check(observed) if maybe_signed else None
    why = final_check(expected if already or maybe_signed else observed)
    if why:
        return refuse("rejected", f"final check: {why}", "stale")
    if bundle is None or bundle.is_symlink() or not bundle.is_file():
        return refuse("rejected", "the Result carries no series bundle", "validation")
    if bundle.stat().st_size > MAX_BUNDLE_BYTES:
        return refuse("rejected", "the series bundle is too large", "validation")
    start = _start(proposal, task, record)
    try:
        publisher.fresh_workspace(work)
        auth = _auth_env(read_token)
        _fetch(work, _url(task["fork"]), expected, auth)
        _fetch(work, _url(record["upstream"]["full_name"]), record["upstream"]["base_sha"], auth)
        if _git(work, "bundle", "verify", "--quiet", str(bundle), check=False).returncode:
            raise PushRejected("the series bundle does not verify against the expected head")
        _git(work, "bundle", "unbundle", str(bundle))
        kind = _git(work, "cat-file", "-t", head, check=False).stdout.decode().strip()
        if kind != "commit":
            raise PushRejected("the series bundle does not hold the head the proposal names")
        if not _ancestor(work, start, head):
            raise PushRejected(f"the head does not descend from {start[:12]}")
        if not _ancestor(work, record["upstream"]["base_sha"], head):
            raise PushRejected("the head does not descend from the approved upstream base")
        if head == expected:
            raise PushRejected("the series has no commit to push")
        workflows = touches_workflows(work, start, expected, head)
        signed_head = None
        if maybe_signed:
            try:
                _fetch(work, _url(task["fork"]), observed, auth)
                problem = signed_image_problem(work, start=start, image=observed, head=head)
            except PushRejected as e:
                problem = str(e)
            if problem is not None:
                return refuse("rejected", f"final check: {moved or 'the branch moved'}", "stale")
            already, signed_head = True, observed
    except PushRejected as e:
        return refuse("rejected", str(e), "validation")
    except (PushInfraError, subprocess.CalledProcessError, OSError) as e:
        return refuse("infra_error", f"could not prepare the push: {e}", "infrastructure")
    return {"push": True, "status": "push", "reason": None,
            "fork_name": repo["full_name"].split("/", 1)[1], "failure_class": None,
            "workflows": workflows, "head": head, "start": start, "expected_head": expected,
            "base": record["upstream"]["base_sha"], "ref": task["ref"], "fork": task["fork"],
            "already_pushed": already, "signed_head": signed_head}


def read_branch(work: Path, fork: str, ref: str, token: str | None) -> str | None:
    """The head of ``ref`` on ``fork``, read with ``git ls-remote``, or None
    when the branch does not exist. Raises ``PushInfraError``."""
    p = _git(work, "ls-remote", _url(fork), f"refs/heads/{ref}", check=False,
             env=_auth_env(token))
    if p.returncode:
        raise PushInfraError(f"could not read {ref}: {p.stderr.decode()[-300:]}")
    line = p.stdout.decode().split()
    return line[0] if line else None


# The waits between the reads of the branch after a push, in seconds: a read
# that fails is tried again, so one failed read does not hide a landed push.
READ_BACK_WAITS = (2, 5, 10)


def _read_back(work: Path, fork: str, ref: str, token: str | None) -> str | None:
    """``read_branch``, tried again after each of ``READ_BACK_WAITS``."""
    for wait in (*READ_BACK_WAITS, None):
        try:
            return read_branch(work, fork, ref, token)
        except PushInfraError:
            if wait is None:
                raise
            time.sleep(wait)
    raise PushInfraError("unreachable")


# The waits between the attempts of a push that did not land, in seconds:
# GitHub can refuse the first use of a token it just minted (HTTP 403).
PUSH_WAITS = (5, 15, 30)


def push(prepared: dict, *, work: Path, token: str | None,
         runner: Callable[[Path, list[str], dict], subprocess.CompletedProcess] | None = None
         ) -> dict:
    """Sign the prepared series (``sign_series``), push the signed head with
    the lease on the expected head, and read the branch back. ``status`` is
    ``pushed`` when the branch is at the signed head, which the outcome
    names (``head``, with the delivered head as ``series_head``),
    ``rejected`` (``stale``) when the branch moved away from the expected
    head, or (``validation``) for a series that cannot be signed, and
    ``push_failed`` when the signing failed, or the branch is still at the
    expected head or could not be read. A ``push_failed`` outcome proves
    nothing about the branch: the controller reads it again, records a push
    that landed, and requests a fresh task otherwise.

    The branch is read first: at a signed image of the delivered head
    (``signed_image_problem``), the push already landed (an earlier run of
    this step) and nothing is signed or pushed. A push that failed and left
    the branch at the expected head is sent again after each of
    ``PUSH_WAITS``, with the same token, the same signed head, and the same
    lease."""
    series, expected, ref, fork, start = (prepared["head"], prepared["expected_head"],
                                          prepared["ref"], prepared["fork"], prepared["start"])

    def pushed(head: str) -> dict:
        return {"status": "pushed", "failure_class": None, "head": head, "series_head": series,
                "reason": None, "workflows": prepared.get("workflows", False)}

    def landed(observed: str | None) -> bool:
        if observed in (None, expected):
            return False
        if observed in (series, prepared.get("signed_head")):
            return True
        _fetch(work, _url(fork), observed, _auth_env(token))
        return signed_image_problem(work, start=start, image=observed, head=series) is None
    try:
        observed = read_branch(work, fork, ref, token)
        if landed(observed):
            return pushed(observed)
    except (PushInfraError, PushRejected, subprocess.CalledProcessError):
        pass  # The push and its read-back decide.
    try:
        head = sign_series(work, GitData(fork, token), start=start, head=series)
    except PushRejected as e:
        return {"status": "rejected", "failure_class": "validation", "head": series,
                "reason": f"the series cannot be signed: {e}"[:2000]}
    except (PushInfraError, subprocess.CalledProcessError) as e:
        return {"status": "push_failed", "failure_class": "infrastructure", "head": series,
                "reason": f"the series could not be signed: {e}"[:2000]}
    args = publisher.lease_refspec(head, expected, ref)
    run = runner or (lambda w, a, auth: _git(w, "push", "--porcelain", _url(fork), *a,
                                              check=False, env=auth))
    for wait in (*PUSH_WAITS, None):
        error = None
        try:
            p = run(work, args, _auth_env(token))
            if p.returncode:
                error = (p.stderr.decode() if isinstance(p.stderr, bytes)
                         else str(p.stderr))[-300:]
        except Exception as e:  # noqa: BLE001 - the branch is read back below
            error = str(e)[-300:]
        try:
            observed = _read_back(work, fork, ref, token)
        except PushInfraError as e:
            return {"status": "push_failed", "failure_class": "infrastructure", "head": head,
                    "series_head": series,
                    "reason": f"the branch could not be read back: {e}"[:2000]}
        if observed == head:
            return pushed(head)
        if observed != expected:
            break
        if error is None or wait is None:
            return {"status": "push_failed", "failure_class": "infrastructure", "head": head,
                    "series_head": series,
                    "reason": f"the push did not land: {error or 'no error reported'}"[:2000]}
        time.sleep(wait)
    return {"status": "rejected", "failure_class": "stale", "head": head, "series_head": series,
            "reason": f"the branch moved to {observed} before the push"[:2000]}


_MBOX_FROM = re.compile(rb"^From ([0-9a-f]{40}) Mon Sep 17 00:00:00 2001$", re.M)


def _words(text: bytes) -> bytes:
    """``text`` with every run of white space as one space: the form in which
    a commit message and the message of its mail are compared (a mail folds
    and wraps what a commit holds on one line)."""
    return b" ".join(text.split())


def series_problem(work: Path, start: str, head: str, mbox: bytes) -> str | None:
    """Why ``mbox`` is not the series of the pushed commits ``start..head``,
    or ``None`` when it is. The worker gate and the reviewers read the mbox
    the worker delivered, so every check of theirs holds for the pushed
    commits only when the two are the same series:

    * the commits the mails name (their ``From <sha>`` lines) are the pushed
      commits, in order;
    * the message of each mail is the message of the mail ``git
      format-patch`` writes for its commit, both read with ``git mailinfo``
      and white space aside (so a message that mailinfo cuts, at a ``---``
      line for example, is cut the same way on both sides);
    * the diff of each mail, applied in order from the tree of ``start``
      (``git apply --cached`` on an index of its own), gives the tree of its
      commit.

    Raises ``subprocess.CalledProcessError`` or ``OSError`` when git cannot
    read the pushed commits."""
    pushed = _git(work, "rev-list", "--reverse", f"{start}..{head}").stdout.decode().split()
    reviewed = [m.decode() for m in _MBOX_FROM.findall(mbox)]
    if reviewed != pushed:
        return "the commits of the reviewed series are not the pushed ones"
    if not pushed:
        return None
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "mbox").write_bytes(mbox)
        (root / "mails").mkdir()
        split = _git(work, "mailsplit", f"-o{root / 'mails'}", "--keep-cr", str(root / "mbox"),
                     check=False)
        mails = sorted((root / "mails").iterdir())
        if split.returncode or len(mails) != len(pushed):
            return "the reviewed series does not hold one mail for each pushed commit"
        index = {"GIT_INDEX_FILE": str(root / "index")}
        _git(work, "read-tree", start, env=index)
        msg, patch = root / "msg", root / "patch"

        def message(mail: bytes, diff: Path) -> bytes | None:
            """The subject and message ``git mailinfo`` reads in ``mail``,
            whose diff it writes to ``diff``."""
            info = _git(work, "mailinfo", "-b", "--encoding=UTF-8", str(msg), str(diff),
                        input=mail, check=False)
            if info.returncode:
                return None
            subject = b" ".join(line.split(b":", 1)[1] for line in info.stdout.splitlines()
                                if line.startswith(b"Subject:"))
            return _words(subject + b" " + msg.read_bytes())

        for sha, mail in zip(pushed, mails):
            own = _git(work, "format-patch", "--stdout", "--no-stat", "-1", sha).stdout
            reviewed_message = message(mail.read_bytes(), patch)
            if reviewed_message is None:
                return f"the mail of commit {sha[:12]} of the reviewed series cannot be read"
            if reviewed_message != message(own, root / "own"):
                return (f"the message of commit {sha[:12]} is not the message of its mail in "
                        "the reviewed series")
            if patch.stat().st_size:
                applied = _git(work, "apply", "--cached", "--whitespace=nowarn", str(patch),
                               check=False, env=index)
                if applied.returncode:
                    return (f"the diff of commit {sha[:12]} in the reviewed series does not "
                            "apply on the commit before it")
            tree = _git(work, "write-tree", env=index).stdout.decode().strip()
            if tree != _git(work, "rev-parse", f"{sha}^{{tree}}").stdout.decode().strip():
                return (f"the diff of commit {sha[:12]} in the reviewed series is not the "
                        "change the pushed commit makes")
    return None


def gitlink_problem(work: Path, url: str, commit: str, *, superproject: str) -> str | None:
    """Why ``commit`` may not be the new commit of a submodule whose
    ``.gitmodules`` URL at the base is ``url``, or ``None``: the URL must
    name a GitHub repository (``publisher.submodule_repository``, relative
    to the ``superproject`` repository), and the commit must be the tip of
    one of its branches or tags or in the history of its default branch.
    Read anonymously over https, in a scratch repository inside ``work``
    that holds only commits (``--filter=tree:0``); the commit is never
    fetched by its SHA, which GitHub serves from any fork of the network,
    and nothing of the submodule reaches a checkout."""
    full = publisher.submodule_repository(url, superproject)
    if full is None:
        return f"the submodule URL {url!r} at the base is not a GitHub repository over https"
    remote = _url(full)
    scratch = work / "submodules" / full.replace("/", "--")
    if not scratch.exists():
        publisher.fresh_workspace(scratch)
    listed = _git(scratch, "ls-remote", remote, "HEAD", "refs/heads/*", "refs/tags/*", check=False)
    if listed.returncode:
        return f"the branches of {full} cannot be read: {listed.stderr.decode()[-300:]}"
    if commit in {line.split()[0] for line in listed.stdout.decode().splitlines() if line.strip()}:
        return None
    # Only the ancestry of these commits is read: nothing of them is checked
    # out or published, so the fetch skips the fsck that would refuse a
    # history holding a malformed time zone (git passes no `fetch.fsck.*`
    # severity to the index-pack of a promisor pack).
    fetched = _git(scratch, "fetch", "--quiet", "--no-tags", "--filter=tree:0", remote,
                   "+HEAD:refs/default", check=False, env={"GIT_NO_LAZY_FETCH": "1"},
                   extra_config=UNCHECKED_FETCH)
    if fetched.returncode:
        return f"the default branch of {full} cannot be read: {fetched.stderr.decode()[-300:]}"
    known = _git(scratch, "cat-file", "-e", f"{commit}^{{commit}}", check=False,
                 env={"GIT_NO_LAZY_FETCH": "1"}).returncode == 0
    if known and _ancestor(scratch, commit, "refs/default"):
        return None
    return (f"commit {commit} is not on a branch or tag of {full}, nor in the history of "
            "its default branch")


def gitlink_problems(work: Path, base: str, head: str, *, superproject: str) -> list[str]:
    """Why a submodule commit of the series ``base..head`` may not be
    published (``publisher.series_gitlinks``): a gitlink at a path that is
    no submodule of the base, or a commit ``gitlink_problem`` refuses."""
    urls = publisher.submodule_urls(work, base)
    problems = []
    for path, commit in publisher.series_gitlinks(work, base, head):
        why = (gitlink_problem(work, urls[path], commit, superproject=superproject)
               if path in urls else "submodule (gitlink) that is not one of the base")
        if why:
            problems.append(f"{path}: {why}")
    return problems


_GLOB_CHARS = frozenset("*?[]")


def check(*, record: dict, task: dict, proposal: dict, prepared: dict, work: Path,
          mbox: Path, report: Path | None, agent_log: Path | None) -> dict:
    """The checks that remain, run on the pushed commits: ``{"status":
    "accepted"}``, or ``{"status": "rejected", "stage", "reason"}``. A
    rejection does not undo the push (``reject_pushed_patch``).

    It never raises: a check that cannot run (git cannot read the pushed
    commits, a file is unreadable) is a rejection at stage ``check`` with the
    error as its reason, so the outcome always says why."""
    def rejected(stage: str, reason: str) -> dict:
        return {"status": "rejected", "stage": stage, "reason": reason[:2000]}
    try:
        return _check(record=record, task=task, proposal=proposal, prepared=prepared, work=work,
                      mbox=mbox, report=report, agent_log=agent_log, rejected=rejected)
    except subprocess.CalledProcessError as e:
        detail = (e.stderr or b"").decode(errors="replace")[-300:]
        return rejected("check", f"the checks after the push could not run: {e}: {detail}")
    except Exception as e:  # noqa: BLE001 - the outcome must say why
        return rejected("check", f"the checks after the push could not run: "
                                 f"{type(e).__name__}: {e}")


def _check(*, record: dict, task: dict, proposal: dict, prepared: dict, work: Path,
           mbox: Path, report: Path | None, agent_log: Path | None,
           rejected: Callable[[str, str], dict]) -> dict:
    from scripts import worker_gate

    try:
        gate = worker_gate.validate(task, proposal, mbox, report, agent_log)
    except worker_gate.ReviewersUnavailable as e:
        return rejected(e.stage, f"the patch was not independently reviewed: {e}")
    except worker_gate.ReviewLoopRejected as e:
        return rejected("review_loop", str(e))
    except (worker_gate.WorkerGateError, schemas.SchemaError, ValueError, OSError) as e:
        return rejected("worker_gate", str(e))
    if gate.get("status") != "accepted":
        return rejected("worker_gate", f"the patch is {gate.get('status')}")
    head, start, expected, base = (prepared["head"], prepared["start"], prepared["expected_head"],
                                   prepared["base"])
    problem = series_problem(work, start, head, mbox.read_bytes())
    if problem:
        return rejected("series", f"{problem}; deliver `patches.mbox` as the unedited output "
                                  "of `git format-patch --stdout` of the commits in "
                                  "`series.bundle`")
    delta = _paths(work, expected, head)
    claimed = list(proposal.get("changed_files") or [])
    problems = []
    if set(delta) != set(claimed):
        problems.append(f"the proposal claims files {sorted(claimed)} but the push changes "
                        f"{sorted(delta)}")
    if len(delta) > SCOPE_PATHS_MAX:
        problems.append(f"the push changes {len(delta)} files, more than {SCOPE_PATHS_MAX}")
    globs = list(task.get("allowed_paths") or [])
    upstream_facing = record.get("upstream_pr") is not None
    # A workflow file outside the scope that only `{debug}` commits change
    # is admitted on the development branch (`publisher.debug_workflow_paths`):
    # it is no extension of the scope and never joins it.
    debug_only = publisher.debug_workflow_paths(work, base, head, list(DEBUG_WORKFLOW_GLOBS)) \
        if not upstream_facing else (lambda _path: False)
    outside = sorted(p for p in delta if not scope_covers(p, globs) and not debug_only(p))
    if outside and (task.get("review_scope_extension") or task.get("legacy_scope_extension")):
        # A repair backed by review feedback may change exact paths the plan
        # missed; they join the admitted scope when the Result is accepted.
        # A path with a glob character would join it as a pattern.
        try:
            globbed = [p for p in outside if _GLOB_CHARS & set(p)]
            if globbed:
                raise ValueError(f"review scope extensions must be exact paths: {globbed[:3]}")
            validate_scope_paths(outside)
            validate_scope_paths(list(dict.fromkeys(globs + outside)))
            globs.extend(outside)
        except ValueError as exc:
            problems.append(f"invalid review scope extension: {exc}")
    scope = publisher.Scope(allowed_globs=globs, upstream_facing=upstream_facing,
                            history="append" if proposal["operation"] == "append" else "rewrite",
                            debug_workflows=True)
    found = publisher.validate_update(work, base=base, expected_head=expected, candidate=head,
                                      scope=scope)
    problems.extend(found.problems)
    if not problems:
        # A submodule the series moves: each commit it records, in any
        # commit of the series, must come from the repository the base
        # records, so the series cannot point it at a commit of an unrelated
        # repository or of a fork of it.
        problems.extend(gitlink_problems(work, base, head,
                                         superproject=record["upstream"]["full_name"]))
    if problems:
        return rejected("scope", "; ".join(problems[:5]))
    # The files that may join the admitted scope: a workflow file outside it
    # that only `{debug}` commits change is not one.
    return {"status": "accepted",
            "changed_files": [p for p in delta if scope_covers(p, globs) or not debug_only(p)]}


def _load(path: Path) -> dict:
    return json.loads(path.read_text())


def main(argv=None) -> int:
    """CLI of the worker run's push job.

    python -m scripts.fork_push prepare --record R --task T --proposal P --bundle B --work W --out O
    python -m scripts.fork_push push --prepared O --work W --out OUT
    python -m scripts.fork_push check --record R --task T --proposal P --prepared O --work W \
        --mbox M [--report REP] [--agent-log LOG] --outcome OUT

    The fork token comes from UPSTREAMING_FORK_TOKEN (push only)."""
    from pipeline.collect import Api, branch_head, repository

    ap = argparse.ArgumentParser(prog="python -m scripts.fork_push")
    ap.add_argument("cmd", choices=["prepare", "push", "check"])
    for name in ("--record", "--task", "--proposal", "--bundle", "--prepared", "--mbox",
                 "--report", "--agent-log", "--out", "--outcome"):
        ap.add_argument(name, type=Path)
    ap.add_argument("--work", type=Path, required=True)
    a = ap.parse_args(argv)
    if a.cmd == "prepare":
        record = _load(a.record)
        task, proposal = _load(a.task), _load(a.proposal)
        api = Api()
        res = prepare(record=record, task=task, proposal=proposal, bundle=a.bundle, work=a.work,
                      policy=load_policy(),
                      fork_lookup=lambda name: repository(api, name),
                      observe_head=lambda: (branch_head(api, task["fork"], task["ref"]) or {}).get("head"))
        a.out.write_text(json.dumps(res, indent=2))
        return 0
    if a.cmd == "push":
        token = os.environ.pop("UPSTREAMING_FORK_TOKEN", None)
        res = push(_load(a.prepared), work=a.work, token=token)
        a.out.write_text(json.dumps(res, indent=2))
        return 0 if res["status"] == "pushed" else 1
    outcome = _load(a.outcome)
    if outcome.get("status") == "pushed":
        record = _load(a.record)
        outcome["check"] = check(record=record, task=_load(a.task), proposal=_load(a.proposal),
                                 prepared=_load(a.prepared), work=a.work, mbox=a.mbox,
                                 report=a.report if a.report and a.report.is_file() else None,
                                 agent_log=a.agent_log if a.agent_log and a.agent_log.is_file()
                                 else None)
        if outcome["check"].get("changed_files") is not None:
            outcome["changed_files"] = outcome["check"].pop("changed_files")
        a.outcome.write_text(json.dumps(outcome, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
