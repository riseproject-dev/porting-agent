# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The trusted check of the submission rewrite.

At `/upstreaming submit-upstream` one uncredentialed task runs:

* ``submission_rewrite`` (the first step of ``handoff.preparing``) reshapes the non-debug
  commits of the approved `riscv64-dev` series after the project's commit
  conventions and writes the upstream pull request title and description
  after its pull request template and contributing instructions, then
  reviews both with the review loop of ``pi-subagents`` (``review_loop``).
  Its Result (``proposal.json``, ``schemas/submission_rewrite.schema.json``,
  and ``patches.mbox``, ``git format-patch`` on the frozen base) and its
  report, which holds the loop, are untrusted.

Trusted code decides, without a token, in a fresh repository
(``check_rewrite``):

* the rewritten series rebuilds on the frozen base, under the App identity,
  to a deterministic head; it and every one of its commits pass the
  publisher's validation of an upstream-facing rewrite (scope, no debug
  commit, no merge, no forbidden workflow content, no symlink, no new
  executable mode, no gitlink other than an existing submodule moved to
  another commit with ``.gitmodules`` unchanged); each commit touches only
  paths the approved series changes, every reviewed tree holds only content
  of the base or of the approved series (so a submodule commit is one of
  the approved series, which the check after the push read,
  ``fork_push.gitlink_problems``, and is not read again), and every
  reviewed tree is a tree of the approved series
  without its ``{debug}`` commits, in its order, so commits may be squashed
  and reworded but not reordered or split (``intermediate_problems``);
* its tree is exactly the tree of the approved series without its
  ``{debug}`` commits: the rewrite changes no code;
* every attribution trailer names the App's commit identity or repeats one
  of the approved commits;
* its commit messages follow the plan's measurable commit rules, and the
  description has every required section of the pull request template;
* the worker's review loop ran at least one round and left no P0 finding
  open (``review_loop.check``).

A rewrite that fails a check, leaves a P0 finding of its review open, or
reports that the series cannot be shaped without a code change, returns to
development with the reasons as feedback (``reject_submission_rewrite``). A
Result that is not usable (malformed, for another task or series, without
its series, or with a review loop that is missing or contradicts itself) is
a task without a usable Result: ``allocate_task_retry`` within its budget,
never a verdict.
The trusted handoff workflow then builds `riscv64` from the same series,
checks it again, requires exactly the head this check computed, and pushes
that series signed: each commit created again through the Git Data API of
the fork, with the same tree and message (``handoff.build_upstream_branch``).

A task whose payload carries a history (``context.history``) must also
return a valid worker report (``worker_report.check``); one without it is a
task without a usable Result.

    python -m scripts.submission check-rewrite --task T --result R --mbox M --report P --out O
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import tempfile
from pathlib import Path
from typing import Any

from pipeline import commit_rules, publisher, schemas, worker_report
from scripts import fork_push, review_loop

REWRITE = "submission_rewrite"
PASS, FAIL = "pass", "fail"
MAX_TITLE = 256
# The description is posted in full in the package comment, which holds at
# most this much of it.
MAX_BODY = 12000
MAX_REASONS = 30
# The most commits a reviewed series may have, as for any upstream-facing
# series the publisher validates.
MAX_COMMITS = publisher.MAX_COMMITS
_SHA = re.compile(r"^[0-9a-f]{40}$")


class CheckError(RuntimeError):
    """The check could not run (a fetch failed): an infrastructure failure,
    not a verdict on the review."""


def _git(work: Path, *args: str, check: bool = True):
    return fork_push._git(work, *args, check=check)


def _out(work: Path, *args: str) -> str:
    return _git(work, *args).stdout.decode().strip()


def text_digest(title: str, body: str) -> str:
    """The digest of the pull request text a review reviews."""
    return hashlib.sha256((str(title) + "\n\n" + str(body)).encode()).hexdigest()


def unusable(reason: str) -> dict:
    """The outcome of a Result that is not a usable rewrite or review: the
    task ended without a usable Result."""
    return {"status": "rejected", "failure_class": "validation", "stage": "submission_check",
            "reason": str(reason)[:2000]}


def rules_for(task: dict, review: dict) -> tuple[dict | None, list[str] | None, list[str]]:
    """The measurable rules and template sections the check applies, and
    notes about where they come from.

    The plan's, from the trusted task payload, when it records them. A
    plan of schema version 1 records none; then the rules and sections the
    rewrite reports having found in the project are applied: they only add
    checks, so an untrusted value can refuse a submission but never admit
    one."""
    context = task.get("context") or {}
    notes = []
    rules, sections = context.get("commit_rules"), context.get("template_sections")
    if rules is None and review.get("commit_rules") is not None:
        rules = review["commit_rules"]
        notes.append("the commit rules the rewrite found (the plan records none)")
    if sections is None and review.get("template_sections") is not None:
        sections = review["template_sections"]
        notes.append("the template sections the rewrite found (the plan records none)")
    return (commit_rules.normalize(rules) if rules is not None else None,
            commit_rules.normalize_sections(sections) if sections is not None else None, notes)


def reconstruct(work: Path, *, fork: str, upstream: str, base: str, approved: str, mbox: bytes,
                scope_paths: list[str], read_token: str | None = None) -> dict:
    """Rebuild the reviewed series and the approved series without its debug
    commits in a fresh repository. Returns the reviewed head, its commits
    (message and tree), the tree of the approved series without its debug
    commits, the tree of the approved head, and the publisher's problems.
    Raises ``CheckError`` when a commit cannot be fetched and
    ``fork_push.PushRejected`` when the series does not apply."""
    from pipeline import handoff

    if len(commit_rules.mbox_starts(mbox)) > MAX_COMMITS:
        raise fork_push.PushRejected(f"the series has more than {MAX_COMMITS} commits")
    try:
        head = fork_push.rebuild(work, fork=fork, upstream=upstream, expected_head=approved,
                                    base_sha=base, mbox=mbox, operation="rewrite",
                                    read_token=read_token)
    except fork_push.PushInfraError as error:
        raise CheckError(str(error)) from None
    reviewed = _revs(work, base, head)
    if len(reviewed) > MAX_COMMITS:
        # Refused before any commit is validated, so a long series costs no
        # per-commit work.
        raise fork_push.PushRejected(
            f"the series has {len(reviewed)} commits, more than {MAX_COMMITS}")
    try:
        clean, _removed = handoff.rebuild_without_debug(work, base=base, head=approved)
    except handoff.HandoffInvalid as error:
        raise fork_push.PushRejected(f"the approved series: {error}") from None
    commits = [{"sha": sha, "message": _message(work, sha),
                "tree": _out(work, "rev-parse", f"{sha}^{{tree}}")}
               for sha in reviewed]
    approved_messages = [_message(work, sha) for sha in _revs(work, base, clean)]
    scope = publisher.Scope(allowed_globs=list(scope_paths), upstream_facing=True,
                            history="rewrite")
    report = publisher.validate_update(work, base=base, expected_head=approved, candidate=head,
                                       scope=scope)
    problems = list(report.problems) + intermediate_problems(
        work, base=base, approved=approved, clean=clean,
        reviewed=[c["sha"] for c in commits], scope=scope)
    return {"head": head, "commits": commits,
            "tree": _out(work, "rev-parse", f"{head}^{{tree}}"),
            "clean_tree": _out(work, "rev-parse", f"{clean}^{{tree}}"),
            "candidate_tree": _out(work, "rev-parse", f"{approved}^{{tree}}"),
            "approved_messages": approved_messages,
            "problems": problems}


def _revs(work: Path, base: str, head: str) -> list[str]:
    return [s for s in _out(work, "rev-list", "--reverse", f"{base}..{head}").split() if s]


def _message(work: Path, sha: str) -> str:
    return _git(work, "show", "-s", "--format=%B", sha).stdout.decode("utf-8", "replace") \
        .rstrip("\n")


def _changes(work: Path, old: str, new: str) -> list[tuple[str, str | None, str | None]]:
    """The paths ``new`` changes relative to ``old``, each with its mode and
    blob in ``new`` (``None`` for a deleted path)."""
    fields = _git(work, "diff-tree", "-r", "-z", "--no-renames", old, new).stdout \
        .decode("utf-8", "surrogateescape").split("\0")
    out = []
    for i in range(0, len(fields) - 1, 2):
        _old_mode, new_mode, _old_sha, new_sha, status = fields[i].lstrip(":").split()
        out.append((fields[i + 1], None, None) if status == "D" else
                   (fields[i + 1], new_mode, new_sha))
    return out


def intermediate_problems(work: Path, *, base: str, approved: str, clean: str,
                          reviewed: list[str], scope: publisher.Scope) -> list[str]:
    """Why a commit of the reviewed series, not only its head, may not be
    published upstream. Each commit passes the publisher's validation of an
    upstream-facing rewrite against the base (scope, forbidden workflow
    content, symlinks, gitlinks other than a submodule update, modes); each
    path a commit touches is a path
    the approved series without its debug commits changes; and every file of
    every reviewed tree is the base's or one the approved series without its
    debug commits has in one of its trees (the same path, mode, and blob);
    and every reviewed tree is a tree of that series, in its order
    (``series_tree_problems``). A series that adds and later reverts
    anything else, or brings back content the approved series removed, is
    refused, even when its head has the approved tree."""
    allowed_paths = {path for path, _mode, _blob in _changes(work, base, clean)}
    approved_entries: set[tuple[str, str | None, str | None]] = set()
    for sha in _revs(work, base, clean):
        approved_entries.update(_changes(work, base, sha))
    problems = series_tree_problems(work, clean=_revs(work, base, clean), reviewed=reviewed)
    for sha in reviewed[:-1]:
        report = publisher.validate_update(work, base=base, expected_head=approved,
                                           candidate=sha, scope=scope)
        problems += [f"commit {sha[:12]}: {p}" for p in report.problems]
    for sha in reviewed:
        parent = _out(work, "rev-parse", f"{sha}^")
        touched = sorted({path for path, _m, _b in _changes(work, parent, sha)} - allowed_paths)
        if touched:
            problems.append(f"commit {sha[:12]} touches {', '.join(touched[:5])}, which the "
                            "approved series does not change")
        foreign = sorted(path for path, mode, blob in _changes(work, base, sha)
                         if path in allowed_paths and (path, mode, blob) not in approved_entries)
        if foreign:
            problems.append(f"commit {sha[:12]} has content in {', '.join(foreign[:5])} that no "
                            "commit of the approved series has")
    return problems


def series_tree_problems(work: Path, *, clean: list[str], reviewed: list[str]) -> list[str]:
    """Why the trees of the reviewed commits are not trees of the approved
    series without its debug commits, in its order. Each reviewed commit must
    have the tree of a commit of that series later than the tree of the
    reviewed commit before it: commits may be squashed (trees skipped) and
    reworded (the same trees), but not reordered, split into trees the
    series never has, or made to bring back content the series removed."""
    trees = [_out(work, "rev-parse", f"{sha}^{{tree}}") for sha in clean]
    problems = []
    last = -1
    for sha in reviewed:
        tree = _out(work, "rev-parse", f"{sha}^{{tree}}")
        index = next((i for i in range(last + 1, len(trees)) if trees[i] == tree), None)
        if index is None:
            earlier = tree in trees[:last + 1]
            problems.append(f"commit {sha[:12]} has a tree that "
                            + ("comes earlier in" if earlier else "is not a tree of")
                            + " the approved series without its debug commits")
            continue
        last = index
    return problems


def _identity_problem(task: dict, result: dict) -> str | None:
    for result_key, task_key in (("contribution_id", "contribution_id"),
                                 ("expected_revision", "revision"),
                                 ("expected_head", "expected_head")):
        if result.get(result_key) != task.get(task_key):
            return f"the Result's {result_key} does not answer the task"
    return None


def _exact(task: dict, kind: str) -> bool:
    return task.get("task") == kind and bool(_SHA.match(str(task.get("expected_head") or ""))) \
        and bool(_SHA.match(str(task.get("base_sha") or "")))


def _report(task: dict, report: bytes | dict | None) -> tuple[dict | None, str | None]:
    """The worker report and why it does not answer the task, or ``None``. A
    task that carries a history must return a valid report."""
    try:
        return worker_report.check(task, report), None
    except worker_report.ReportError as error:
        return None, f"the worker report is missing or invalid: {error}"


def check_rewrite(task: dict, rewrite: dict, mbox: bytes | None, *,
                  workdir: Path | None = None, read_token: str | None = None,
                  report: bytes | dict | None = None, agent_log: Path | None = None) -> dict:
    """The trusted outcome of one submission rewrite Result. ``report`` is
    the worker's ``report.json``, ``agent_log`` the agent's stdio log (the
    reviewer launches it shows must bear out the rounds of the report)."""
    out: dict[str, Any] = {"status": REWRITE, "stage": "submission_check",
                           "approved_head": task.get("expected_head"),
                           "base_sha": task.get("base_sha")}

    def fail(reasons: list[str], **extra) -> dict:
        return dict(out, verdict=FAIL, reasons=[str(r)[:2000] for r in reasons][:MAX_REASONS],
                    **extra)

    if not _exact(task, REWRITE):
        return unusable("the task is not a submission rewrite of an exact head")
    parsed, problem = _report(task, report)
    if problem:
        return unusable(problem)
    try:
        schemas.validate("submission_rewrite", rewrite)
    except schemas.SchemaError as error:
        return unusable(f"the rewrite is malformed: {error}")
    problem = _identity_problem(task, rewrite)
    if problem:
        return unusable(problem)
    if rewrite["verdict"] == FAIL:
        return fail([f"rewrite: {r}" for r in rewrite["reasons"]])
    # The worker reviewed the series and text in its own run: a P0 finding it
    # left open is a reason to return to development, and a loop that is
    # missing or unusable is a Result that is not usable.
    digest = hashlib.sha256(mbox or b"").hexdigest()
    try:
        loop = review_loop.check(parsed, series_digest=digest,
                                 text_digest=text_digest(rewrite["title"], rewrite["body"]),
                                 launches=review_loop.log_launches(agent_log))
    except review_loop.ReviewersUnavailable as error:
        # No review ran: a failure of the pipeline, not a verdict on the
        # rewrite. The reconciler relaunches the task with nothing charged.
        return {"status": "unreviewed", "failure_class": None,
                "stage": "agent_log" if error.stage == "agent_log" else "submission_check",
                "reason": str(error)[:2000]}
    except review_loop.OpenP0 as error:
        return fail([f"review loop: P0 finding left open: {title}" for title in error.titles])
    except review_loop.LoopError as error:
        return unusable(str(error))
    title, body = rewrite["title"], rewrite["body"]
    if "\n" in title or "\r" in title or not title.strip() or len(title) > MAX_TITLE:
        return unusable("the title is not one line of at most 256 characters")
    if len(body) > MAX_BODY:
        return unusable(f"the description has {len(body)} characters, more than {MAX_BODY}")
    if not mbox or rewrite["series_digest"] != digest:
        return unusable("the rewritten series is missing or does not match its digest")
    try:
        rules, sections, notes = rules_for(task, rewrite)
    except commit_rules.RuleError as error:
        return fail([f"check: invalid rules: {error}"])
    tmp = tempfile.TemporaryDirectory(prefix="upstreaming-review-") if workdir is None else None
    work = Path(tmp.name) / "repo" if tmp else workdir
    try:
        try:
            built = reconstruct(work, fork=task["fork"], upstream=task["upstream"],
                                base=task["base_sha"], approved=task["expected_head"], mbox=mbox,
                                scope_paths=task.get("allowed_paths") or [],
                                read_token=read_token)
        except fork_push.PushRejected as error:
            return fail([f"check: the rewritten series does not rebuild: {error}"])
    finally:
        if tmp:
            tmp.cleanup()
    messages = [c["message"] for c in built["commits"]]
    reasons = [f"check: {p}" for p in built["problems"]]
    if built["tree"] != built["clean_tree"]:
        reasons.append("check: the rewritten series changes the tree of the approved series "
                       "without its debug commits; the rewrite may not change code")
    reasons += [f"check: {p}" for p in commit_rules.series_problems(messages, rules)]
    reasons += [f"check: {p}" for p in commit_rules.attribution_problems(
        messages, built["approved_messages"])]
    text = [f"check: {p}" for p in commit_rules.body_problems(body, sections)]
    if text and not reasons:
        # Only the description is wrong, as when it is too long: development
        # writes no description, so a fresh rewrite writes it again.
        return unusable("; ".join(text))
    reasons += text
    result = {"title": title, "body": body, "head": built["head"], "series_digest": digest,
              "text_digest": text_digest(title, body),
              "commits": [{"message": c["message"], "tree": c["tree"]} for c in built["commits"]],
              "clean_tree": built["clean_tree"], "candidate_tree": built["candidate_tree"],
              "rules_from": notes}
    if reasons:
        return fail(reasons, **result)
    # The stamp of a pass that went through the worker's review loop: a pass
    # without it was checked before the loop existed.
    return dict(out, verdict=PASS, reasons=[], review_loop_rounds=loop["rounds"], **result)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m scripts.submission")
    parser.add_argument("command", choices=["check-rewrite"])
    parser.add_argument("--task", type=Path, required=True)
    parser.add_argument("--result", type=Path, required=True,
                        help="the rewrite proposal.json")
    parser.add_argument("--mbox", type=Path, help="the rewritten series (check-rewrite)")
    parser.add_argument("--report", type=Path,
                        help="the worker's report.json (required when the task carries a history)")
    parser.add_argument("--agent-log", type=Path, help="the agent's stdio log")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    task = json.loads(args.task.read_text())
    try:
        result_value = json.loads(args.result.read_text())
        try:
            report = worker_report.read(args.report)
        except worker_report.ReportError:
            # A link or a non-regular file is no report: refused below when
            # the task carries a history.
            report = None
        mbox = args.mbox.read_bytes() if args.mbox and args.mbox.is_file() \
            and not args.mbox.is_symlink() else None
        result = check_rewrite(task, result_value, mbox, report=report, agent_log=args.agent_log)
    except (OSError, ValueError) as error:
        result = unusable(f"the Result cannot be read: {str(error)[:300]}")
    except CheckError as error:
        result = {"status": "infra_error", "failure_class": "infrastructure",
                  "stage": "submission_check", "reason": str(error)[:2000]}
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
