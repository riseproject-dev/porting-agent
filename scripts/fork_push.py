# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The push of a worker run's own commits to its fork, and the checks made
after it.

The worker commits its patch in its checkout of the fork and delivers the
commits as a git bundle (``porting-out/series.bundle``) with its proposal,
which names the head it delivers (``head``). A job of the same worker run
pushes exactly that commit, so the head on the branch is the head the Result
names, and the controller accepts the Result by reading the branch head and
comparing (``reconcile.fold_patch_result``).

Three steps, each its own command of the worker run's ``push`` job:

1. ``prepare`` (no token): the static checks of the proposal against the
   trusted task and record (``check_proposal``), the final check of the
   record (``lifecycle.publication_check``) against the branch head read
   right now, and the unbundling of the commits into a fresh bare repository
   this module creates, with the fork's expected head and the upstream base
   fetched by exact SHA. It reports whether the commits change workflow
   files, so the token is minted with ``workflows: write`` only then. A
   ``read_only`` policy pushes nothing.
2. ``push`` (a token for exactly this fork, ``contents: write``): pushes the
   head with a lease on the expected head (``publisher.lease_refspec``) and
   reads the branch back. Nothing is recorded as an operation: the branch
   head is the receipt, and the controller reads it again.
3. ``check`` (no token): the checks that remain run on the pushed commits:
   the worker gate (the review loop and its reviewer launches, no open P0
   finding, the riscv64 reproduction, the commit rules and the series
   requirements, ``worker_gate.validate``), the mbox the gate and the
   reviewers read holds exactly the pushed commits, message and diff
   (``series_problem``), and the pushed series against the admitted scope
   (``publisher.validate_update``). A failure does not undo the push: the
   controller records the head and returns the contribution to
   ``fix_needed`` (``reject_pushed_patch``).

A branch that is already at the head the Result names is a push that landed:
``prepare`` accepts it and ``push`` reads the branch before it pushes and
pushes nothing. The workflow uses only the first attempt of a run
(``run_result``), so a re-run of the job does nothing; a push that landed is
recovered by the controller, which reads the branch itself whatever this job
reports.

The git helpers (``_git``, ``_auth_env``, ``_url``, ``rebuild``) are shared
with the trusted handoff and submission checks, which rebuild a reviewed
series from an mbox.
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


def _fetch(work: Path, url: str, sha: str, auth: dict) -> None:
    p = _git(work, "fetch", "--quiet", "--no-tags", "--filter=blob:none", url, sha, check=False,
             env=auth)
    if p.returncode:
        err = p.stderr.decode()[-300:]
        # A SHA the remote does not have is a stale or invalid proposal;
        # anything else (auth, network, 5xx) is infrastructure.
        if "not our ref" in err or "unadvertised object" in err or "couldn't find remote ref" in err:
            raise PushRejected(f"commit {sha[:12]} not on the remote: {err}")
        raise PushInfraError(f"could not fetch {sha[:12]}: {err}")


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
    why = lifecycle.publication_check(record, expected_revision=task["revision"],
                                      expected_head=expected,
                                      observed_head=expected if already else observed,
                                      ref=task.get("ref"), repository=task["fork"],
                                      expected_generation=generation, task_key=task_key)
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
    except PushRejected as e:
        return refuse("rejected", str(e), "validation")
    except (PushInfraError, subprocess.CalledProcessError, OSError) as e:
        return refuse("infra_error", f"could not prepare the push: {e}", "infrastructure")
    return {"push": True, "status": "push", "reason": None,
            "fork_name": repo["full_name"].split("/", 1)[1], "failure_class": None,
            "workflows": workflows, "head": head, "start": start, "expected_head": expected,
            "base": record["upstream"]["base_sha"], "ref": task["ref"], "fork": task["fork"],
            "already_pushed": already}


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
    """Push the prepared head with the lease on the expected head and read
    the branch back. ``status`` is ``pushed`` when the branch is at the head
    the Result names, ``rejected`` (``stale``) when the branch moved away
    from the expected head, and ``push_failed`` when the branch is still at
    the expected head or could not be read. A ``push_failed`` outcome proves
    nothing about the branch: the controller reads it again, records a push
    that landed, and requests a fresh task otherwise.

    The branch is read first: at the head the Result names, the push already
    landed (an earlier run of this step) and nothing is pushed. A push that
    failed and left the branch at the expected head is sent again after each
    of ``PUSH_WAITS``, with the same token and the same lease."""
    head, expected, ref, fork = (prepared["head"], prepared["expected_head"], prepared["ref"],
                                 prepared["fork"])
    pushed = {"status": "pushed", "failure_class": None, "head": head, "reason": None,
              "workflows": prepared.get("workflows", False)}
    try:
        if read_branch(work, fork, ref, token) == head:
            return pushed
    except PushInfraError:
        pass  # The push and its read-back decide.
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
                    "reason": f"the branch could not be read back: {e}"[:2000]}
        if observed == head:
            return pushed
        if observed != expected:
            break
        if error is None or wait is None:
            return {"status": "push_failed", "failure_class": "infrastructure", "head": head,
                    "reason": f"the push did not land: {error or 'no error reported'}"[:2000]}
        time.sleep(wait)
    return {"status": "rejected", "failure_class": "stale", "head": head,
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
