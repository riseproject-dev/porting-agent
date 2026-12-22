# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Trusted structural gate for uncredentialed worker proposal artifacts."""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import re
from pathlib import Path

from pipeline import commit_rules, publisher, schemas, worker_report
from pipeline.common import DEBUG_WORKFLOW_GLOBS, validate_scope_paths
from pipeline.tasks import WRITE_TASKS
from scripts import review_loop, review_response

MAX_MBOX_BYTES = 4 * 1024 * 1024
# The bytes of the question the gate passes on (the evidence cleans and bounds it again).
MAX_QUESTION = 4000
FORBIDDEN_PATCH_TEXT = (
    "pull_request_target",
    "permissions: write-all",
)


def forbidden_addition(additions: str) -> str | None:
    """What the added lines of a series (without their ``+``) hold that no
    patch may add, or None. A ``secrets.NAME`` reference passes here: the gate has no base tree, and
    the check of the pushed commits (``publisher.secret_problems``) admits a
    name only where the same workflow file references it at the base. Any
    other use of the ``secrets`` context (an index, ``secrets.*``,
    ``toJSON(secrets)``, ``secrets: inherit``) is refused, line by line."""
    for value in FORBIDDEN_PATCH_TEXT:
        if value in additions:
            return value
    for line in additions.splitlines():
        _names, other = publisher.secret_references(line)
        if other:
            return "a use of the secrets context other than secrets.NAME"
    return None


class WorkerGateError(ValueError):
    pass


class ReviewersUnavailable(WorkerGateError):
    """The review loop of the patch never ran (its reviewers were unavailable,
    or the agent's log shows no reviewer launch for its rounds): a failure of
    the pipeline. ``stage`` is where it was found."""

    def __init__(self, message: str, stage: str = "review_loop"):
        super().__init__(message)
        self.stage = stage


class ReviewLoopRejected(WorkerGateError):
    """The patch is valid and its report is readable, but its review loop is
    missing, ran no round, or left a P0 finding open. The Result is rejected
    with the stage ``review_loop``, and the reconciler keeps the report, so
    the next repair reads the findings."""


def _regular(path: Path, *, required: bool) -> bytes | None:
    if not path.exists() and not required:
        return None
    if path.is_symlink() or not path.is_file():
        raise WorkerGateError(f"{path.name}: expected regular file")
    data = path.read_bytes()
    if len(data) > MAX_MBOX_BYTES:
        raise WorkerGateError(f"{path.name}: exceeds artifact limit")
    return data


def _patch_paths(text: str) -> list[str]:
    """The paths a ``git format-patch`` mbox changes, in order and without
    repeats. A rename or copy (``git format-patch`` detects them by default)
    names both of its paths, the source first, and is admitted only with its
    ``rename from``/``rename to`` (or ``copy``) header lines, so each path is
    checked against the scope. A quoted path (spaces or special characters)
    is refused."""
    paths = []
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if not line.startswith("diff --git "):
            continue
        match = re.fullmatch(r"diff --git a/(\S+) b/(\S+)", line)
        if not match:
            raise WorkerGateError("mbox contains a quoted path")
        old, new = match.group(1), match.group(2)
        if old != new:
            header = set()
            for extended in lines[i + 1:]:
                if extended.startswith(("diff --git ", "--- ", "+++ ", "@@", "Binary files ")):
                    break
                header.add(extended)
            if not any({f"{kind} from {old}", f"{kind} to {new}"} <= header
                       for kind in ("rename", "copy")):
                raise WorkerGateError("mbox names two paths in a diff that is not a rename "
                                      "or copy")
        for path in (old, new):
            if path not in paths:
                paths.append(path)
    return paths


_GH_ACT = re.compile(r"(?:^|[\s;&|(])gh\s+act\b")


def _is_gh_act(command: str) -> bool:
    """Whether a reproduction command runs the optional ``gh act`` extension."""
    return bool(_GH_ACT.search(command))


def _direct(command: str, image: str) -> bool:
    """Whether a reproduction command runs directly in the exact riscv64
    image: ``docker run --platform linux/riscv64`` of that exact reference,
    not through ``gh act``."""
    return not _is_gh_act(command) and "docker run" in command \
        and "--platform linux/riscv64" in command and image in command


def _question(proposal: dict, operation: str) -> dict:
    """The gate verdict of a `needs_clarification` outcome: the worker asks a
    question that only a human can answer (its `diagnosis`). It carries no
    patch, so no reproduction or report is required, and the pipeline folds it
    as a wait for a human that charges nothing (`require_clarification`),
    never as a rejection."""
    if operation != "none" or proposal.get("patch_digest") is not None \
            or proposal.get("changed_files"):
        raise WorkerGateError("a question for a human must use operation none and carry no "
                              "patch bytes or changed files")
    question = str(proposal.get("diagnosis") or "").strip()
    if not question:
        raise WorkerGateError("a question for a human needs the question in diagnosis")
    return {
        "status": "needs_clarification",
        "failure_class": None,
        "reason": question[:MAX_QUESTION],
        "changed_files": [],
        "series_paths": [],
        "patch_digest": None,
        "image": None,
        "commands": 0,
        "workflows": 0,
        "direct_commands": 0,
    }


# The development task whose worker may answer the questions it carries
# without changing the branch (`answer_feedback`). In upstream review a human
# answers the reviewers.
ANSWER_TASKS = ("development_repair",)


def answers_only(task: dict, proposal: dict) -> bool:
    """Whether ``proposal`` answers every feedback item ``task`` carries and
    changes nothing: a `no_change` outcome of a development task that carries
    feedback, with a response for each item. A further response answers an
    item of the conversation the task did not carry as feedback; the push job
    posts it only for a comment of the command authority on the development
    PR, and refuses any other (``review_response.apply``)."""
    if task.get("task") not in ANSWER_TASKS or proposal.get("outcome") != "no_change":
        return False
    feedback = review_response.feedback_items(task)
    responses = proposal.get("feedback_responses") or []
    return bool(feedback) and {int(item["comment_id"]) for item in responses} >= set(feedback)


def _answers(task: dict, proposal: dict, operation: str, report_path: Path | None) -> dict:
    """The gate verdict of a Result that answers every question its task
    carried and changes nothing (``answers_only``): it carries no patch, so no
    reproduction is required, and its report is checked as for any Result.
    The push job posts the answers and the pipeline folds it as
    `answer_feedback`, never as a rejection."""
    if operation != "none" or proposal.get("patch_digest") is not None \
            or proposal.get("changed_files"):
        raise WorkerGateError("an answer to the feedback must use operation none and carry no "
                              "patch bytes or changed files")
    ids = [int(item["comment_id"]) for item in proposal.get("feedback_responses") or []]
    if len(ids) != len(set(ids)):
        raise WorkerGateError("the proposal answers a feedback item twice")
    try:
        worker_report.check_path(task, report_path)
    except worker_report.ReportError as error:
        raise WorkerGateError(f"the worker report is missing or invalid: {error}") from None
    return {
        "status": "answered",
        "failure_class": None,
        "reason": str(proposal.get("diagnosis") or "")[:2000],
        "answered": sorted(ids),
        "changed_files": [],
        "series_paths": [],
        "patch_digest": None,
        "image": None,
        "commands": 0,
        "workflows": 0,
        "direct_commands": 0,
    }


def validate(task: dict, proposal: dict, mbox_path: Path, report_path: Path | None = None,
             agent_log: Path | None = None) -> dict:
    schemas.validate("proposal", proposal)
    if task.get("task") not in WRITE_TASKS:
        raise WorkerGateError("worker gate accepts only patch tasks")
    for proposal_key, task_key in (
        ("contribution_id", "contribution_id"),
        ("expected_revision", "revision"),
        ("expected_head", "expected_head"),
    ):
        if proposal.get(proposal_key) != task.get(task_key):
            raise WorkerGateError(f"proposal {proposal_key} does not match task")
    if proposal.get("ref") != task.get("ref"):
        raise WorkerGateError("proposal ref does not match task")
    operation = proposal.get("operation")
    if proposal.get("outcome") == "no_change" and operation != "none":
        raise WorkerGateError("no-change proposal must use operation none")
    if operation not in (task.get("allowed_operations") or []):
        if not (operation == "none" and proposal.get("outcome") != "patch"):
            raise WorkerGateError("proposal operation is not allowed")

    if proposal.get("outcome") == "needs_clarification":
        return _question(proposal, operation)
    if answers_only(task, proposal):
        return _answers(task, proposal, operation, report_path)

    allowed = validate_scope_paths(list(task.get("allowed_paths") or []))
    changed = list(proposal.get("changed_files") or [])
    if len(changed) != len(set(changed)) or len({path.casefold() for path in changed}) != len(changed):
        raise WorkerGateError("proposal changed_files contains duplicates or case collisions")
    validate_scope_paths(changed) if changed else None
    # A repair backed by review feedback may change exact paths the plan
    # missed (`review_scope_extension`, or `legacy_scope_extension`): a path
    # outside the scope is admitted there when it is an exact path, never a
    # pattern. The check of the pushed commits (`fork_push.check`) validates
    # the extension and the controller records it.
    extension = bool(task.get("review_scope_extension") or task.get("legacy_scope_extension"))

    # A workflow file only `{debug}` commits change is admitted outside the
    # scope on the development branch: such a commit adjusts the fork's CI
    # (it disables the jobs that got no runner) and is dropped at
    # submission. The check after the push applies the same rule to the
    # whole branch (`publisher.debug_workflow_paths`).
    early = _regular(mbox_path, required=False) if not task.get("upstream_facing") else None
    try:
        non_debug = set(commit_rules.mbox_non_debug_paths(early)) if early else set()
    except (ValueError, UnicodeError):
        non_debug = None

    def debug_only(path: str) -> bool:
        return early is not None and non_debug is not None and path not in non_debug \
            and any(fnmatch.fnmatchcase(path, glob) for glob in DEBUG_WORKFLOW_GLOBS)

    def out_of_scope(paths: list[str]) -> list[str]:
        return [path for path in paths
                if not any(fnmatch.fnmatchcase(path, item) for item in allowed)
                and not (extension and not set("*?[]") & set(path))
                and not debug_only(path)]

    outside = out_of_scope(changed)
    if outside:
        raise WorkerGateError(f"proposal paths outside approved scope: {outside[:3]}")

    required_mbox = operation in {"append", "rewrite"}
    mbox = _regular(mbox_path, required=required_mbox)
    actual_paths = []
    if required_mbox:
        if not mbox or not mbox.startswith(b"From "):
            raise WorkerGateError("patch operation requires a format-patch mbox")
        digest = hashlib.sha256(mbox).hexdigest()
        if proposal.get("patch_digest") != digest:
            raise WorkerGateError("patch digest mismatch")
        text = mbox.decode("utf-8", "strict")
        actual_paths = _patch_paths(text)
        # ``changed_files`` is the net delta from ``expected_head`` to the
        # series applied (``git diff --name-only --no-renames``), which the
        # trusted publisher rebuilds and compares exactly. The gate has only
        # the mbox, so it bounds the claim: every path the series touches is
        # in scope, and an append (whose delta is the series itself) claims
        # only paths the series touches. The claim may be empty: a rewrite
        # that only rewords commits has no delta, and the publisher compares
        # the claim with the delta exactly, empty or not. A rewrite is built on ``base_sha``,
        # so its delta also names the files it drops from the branch, which
        # no mbox shows; the publisher alone checks those.
        outside = out_of_scope(actual_paths)
        if outside:
            raise WorkerGateError(f"mbox paths outside approved scope: {outside[:3]}")
        unknown = sorted(set(changed) - set(actual_paths))
        if unknown and operation == "append":
            raise WorkerGateError(
                f"mbox paths do not include proposal changed_files: {unknown[:3]}")
        if task.get("upstream_facing") and "{debug}" in text:
            raise WorkerGateError("debug commit is forbidden on an upstream-facing branch")
        additions = "\n".join(
            line[1:] for line in text.splitlines()
            if line.startswith("+") and not line.startswith("+++")
        )
        forbidden = forbidden_addition(additions)
        if forbidden:
            raise WorkerGateError(f"patch adds forbidden workflow content: {forbidden}")
        # Attribution trailers: the worker commits under the App's identity,
        # and the gate has no approved commits to compare with, so every
        # ``*-by:`` trailer of the series must name the App.
        attributed = commit_rules.attribution_problems(commit_rules.mbox_messages(mbox), [])
        if attributed:
            raise WorkerGateError("the series attributes work to someone else: "
                                  + "; ".join(attributed[:4]))
        rules = (task.get("context") or {}).get("commit_rules")
        if rules is not None:
            # The measurable commit conventions of the verified plan, from
            # the trusted task payload. ``{debug}`` commits are exempt; the
            # number of commits is checked at submission, where the review
            # may squash.
            try:
                rules = commit_rules.normalize(rules)
            except commit_rules.RuleError as exc:
                raise WorkerGateError(f"the task carries invalid commit rules: {exc}") from None
            broken = commit_rules.series_problems(commit_rules.mbox_messages(mbox), rules,
                                                  count_commits=False)
            if broken:
                raise WorkerGateError("the series breaks the project's commit conventions: "
                                      + "; ".join(broken[:8]))
        required = (task.get("context") or {}).get("series_requirements")
        if required:
            # The unmet series requirements of the plan this task answers,
            # from the trusted task payload: a non-debug commit must change a
            # matching path, or the worker reports blocked.
            if not isinstance(required, list) or not all(
                    isinstance(r, dict) and isinstance(r.get("id"), str)
                    and isinstance(r.get("paths"), list)
                    and all(isinstance(p, str) for p in r["paths"]) for r in required):
                raise WorkerGateError("the task carries invalid series requirements")
            _met, unmet = commit_rules.changed_paths_by_requirement(
                required, commit_rules.mbox_non_debug_paths(mbox))
            if unmet:
                raise WorkerGateError("the series still does not meet the project's series "
                                      "requirements: " + ", ".join(r["id"] for r in unmet))
    elif mbox is not None or proposal.get("patch_digest") is not None or changed:
        raise WorkerGateError("no-change proposal must not carry patch bytes or changed files")

    reproduction = proposal.get("reproduction")
    if not isinstance(reproduction, dict):
        raise WorkerGateError("worker proposal lacks reproduction evidence")
    image = reproduction.get("image", "")
    if not re.fullmatch(
        r"ghcr\.io/riseproject-dev/porting-agent/ubuntu-24\.04-riscv@sha256:[0-9a-f]{64}",
        image,
    ):
        raise WorkerGateError("reproduction image is not exact-digest pinned")
    if reproduction.get("architecture") != "riscv64":
        raise WorkerGateError("reproduction architecture is not riscv64")
    commands = reproduction.get("commands") or []
    if not commands or not all(isinstance(item.get("exit_status"), int) for item in commands):
        raise WorkerGateError("reproduction command evidence is incomplete")
    # ``gh act`` is an optional aid: its workflow, job and runner-mapping
    # evidence is recorded only when the worker used it, and then in full.
    workflows = reproduction.get("workflows") or []
    if any(not item.get("jobs") or not item.get("runner_mappings") for item in workflows):
        raise WorkerGateError(
            "gh act evidence is incomplete: a recorded workflow needs its jobs and runner mappings")
    direct = [item for item in commands if _direct(item["command"], image)]
    if proposal.get("outcome") in ("patch", "no_change") \
            and not any(item["exit_status"] == 0 for item in direct):
        # The reproduction is the build and test run directly in the exact
        # image; the exit status of a ``gh act`` command is never read here,
        # so a failing ``gh act`` beside passing direct commands is accepted.
        raise WorkerGateError(
            "reproduction lacks a passing direct command in the exact riscv64 image: a "
            "recorded command must contain `docker run --platform linux/riscv64` and the "
            f"full image reference {image} verbatim, not a placeholder such as <image>")
    gate_status = "accepted"
    failure_class = None
    # Plan 8.6: a valid exact-task no_change Result is preserved. It is
    # accepted here so trusted preflight records ``no_change`` without minting
    # a destination token; it is never a validation failure that would
    # allocate a repair task at a new revision.
    if proposal.get("outcome") not in ("patch", "no_change"):
        cluster = str(proposal.get("failure_cluster") or "")
        if cluster.startswith("reproduction-image-infrastructure") and not any(
                item["exit_status"] != 0 and not _is_gh_act(item["command"]) for item in commands):
            raise WorkerGateError("a gh act failure alone is not a reproduction infrastructure "
                                  "blocker: build and test directly in the image")
        gate_status = "infrastructure_blocked" if cluster.startswith(
            "reproduction-image-infrastructure"
        ) else "blocked"
        failure_class = "infrastructure" if gate_status == "infrastructure_blocked" else "code"
    else:
        # The report of the run, checked once the Result is otherwise valid
        # and classified: required when the task carries a history or the
        # Result delivers a patch, and stored for a later task only if this
        # Result is accepted and published. A blocked Result is classified as blocked whatever its
        # report, which is discarded with it.
        try:
            report = worker_report.check_path(task, report_path)
        except worker_report.ReportError as error:
            raise WorkerGateError(f"the worker report is missing or invalid: {error}") from None
        if proposal.get("outcome") == "patch":
            # The patch was reviewed in the worker's run: it is published
            # only when the review loop it reports left no P0 finding open.
            try:
                review_loop.check(report, series_digest=proposal.get("patch_digest"),
                                  launches=review_loop.log_launches(agent_log))
            except review_loop.ReviewersUnavailable as error:
                raise ReviewersUnavailable(f"the review loop of the patch: {error}",
                                           error.stage) from None
            except review_loop.LoopError as error:
                raise ReviewLoopRejected(f"the review loop of the patch: {error}") from None
    return {
        "status": gate_status,
        "failure_class": failure_class,
        "reason": proposal.get("diagnosis") if gate_status != "accepted" else None,
        "changed_files": changed,
        "series_paths": actual_paths,
        "patch_digest": proposal.get("patch_digest"),
        "image": image,
        "commands": len(commands),
        "workflows": len(workflows),
        "direct_commands": len(direct),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m scripts.worker_gate")
    parser.add_argument("--task", type=Path, required=True)
    parser.add_argument("--proposal", type=Path, required=True)
    parser.add_argument("--mbox", type=Path, required=True)
    parser.add_argument("--report", type=Path,
                        help="the worker's report.json (required when the task carries a history)")
    parser.add_argument("--agent-log", type=Path,
                        help="the agent's stdio log: the reviewer launches it shows bear out the rounds")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        task = json.loads(args.task.read_text())
        proposal = json.loads(args.proposal.read_text())
        report = validate(task, proposal, args.mbox, args.report, args.agent_log)
        code = 0
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, schemas.SchemaError,
            WorkerGateError, ValueError) as error:
        report = {"status": "rejected", "reason": str(error)[:2000],
                  "stage": "review_loop" if isinstance(error, ReviewLoopRejected) else "worker_gate"}
        if isinstance(error, ReviewersUnavailable):
            # No review ran: not a rejection of the patch, so nothing is charged.
            report = {"status": "unreviewed", "reason": str(error)[:2000], "stage": error.stage}
        code = 1
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
