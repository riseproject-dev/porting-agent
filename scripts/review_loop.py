# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The review loop of a worker run, and how trusted code reads it.

Every task that delivers a series (a development patch or repair, an upstream
revision, a submission rewrite) reviews it in its own run with a review loop
that its prompt describes and that runs on the ``subagent`` tool of
``pi-subagents``: at most 3 rounds of fresh read-only reviewers, each followed
by a fix pass while a P0 finding or a P1 fix worth doing is found. The worker
records the loop in its report (``review_loop`` of
``schemas/worker_report.schema.json``): the rounds that ran, why the loop
stopped, and every finding with what became of it. The report is the agent's
own account and untrusted; trusted code can check its shape and its P0
findings, not that the reviews happened.

* ``check`` is the trusted check of the loop of a delivered series: at least
  one round ran, the last round reviewed exactly the delivered series (its
  digest) and, for a rewrite, its title and description, and no P0 finding is left open. A P0 finding is closed only
  by a later round than the one that raised it (the fresh reviewers of that
  round confirmed it fixed or withdrew it), never by the worker itself; a
  P0 finding that is deferred is not closed. A loop that fails the check
  makes the Result a rejected proposal, so nothing is pushed.
  A loop that records ``stopped_because: "reviewers_unavailable"``, or that
  reports rounds the agent's own event log does not bear out (fewer successful
  launches of the ``reviewer`` agent through the ``subagent`` tool than rounds,
  see ``reviewer_launches``), is not a failed review but no review:
  ``ReviewersUnavailable``. It is a failure of the pipeline, not of the task, and
  the Result is relaunched with nothing charged. Nothing the worker wrote in
  prose is read for this: only its structured field and the log's tool events.
* ``comment_body`` is the summary of the loop posted, once and without retry,
  as a comment on the commit the worker's publication pushed; it shows in the
  development PR of that commit.

    python -m scripts.review_loop comment --task T --report R --fork F --head SHA
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

from pipeline import comment_links, worker_report
from pipeline.common import APP_COMMIT_NAME

COMMENT_MARKER = "<!-- upstreaming-review-loop:{} -->"
COMMENT_AUTHOR = APP_COMMIT_NAME
_OPEN = ("open", "deferred")
UNAVAILABLE = "reviewers_unavailable"
# The start of the text of a failed tool result that carries no `isError` flag.
_ERROR_TEXT = re.compile(r"(?:error:|failed to |unknown agent|builtin override\b)", re.IGNORECASE)



class LoopError(ValueError):
    """The review loop of a delivered series is missing or inconsistent."""


class ReviewersUnavailable(LoopError):
    """No review ran because the reviewers could not be launched, or the
    log shows no successful reviewer launch for the rounds reported: a failure
    of the pipeline, not a review of the task. ``stage`` is where it was found."""

    def __init__(self, message: str, stage: str = "review_loop"):
        super().__init__(message)
        self.stage = stage


class OpenP0(LoopError):
    """The review loop of a delivered series left P0 findings open
    (``titles``)."""

    def __init__(self, titles: list[str]):
        super().__init__("the review loop ended with a P0 finding open: "
                         + "; ".join(repr(title) for title in titles[:5]))
        self.titles = titles


def check(report: dict | None, *, series_digest: str | None, text_digest: str | None = None,
          delivers_series: bool = True, launches: int | None = None) -> dict | None:
    """The review loop of ``report`` when it is usable, ``None`` when the
    task delivers no series and records none. ``series_digest`` is the
    SHA-256 of the series the Result delivers (``None`` only when it delivers
    none). Raises ``LoopError`` when a delivered series has no loop, no round
    ran, the last round did not review exactly the delivered series (and, when
    ``text_digest`` is given, the delivered text), or the
    loop contradicts itself, and ``OpenP0`` when a P0 finding is open.
    ``launches`` is ``reviewer_launches`` of the agent's log, ``None`` when
    there is no log: an absent log decides nothing, and the loop is judged by
    the report alone. ``ReviewersUnavailable`` is raised when the report says
    no reviewer ran, or when the log shows fewer successful reviewer launches
    than rounds."""
    loop = (report or {}).get("review_loop")
    if loop is None:
        if delivers_series:
            raise LoopError("the worker report records no review loop")
        return None
    if not delivers_series:
        return loop
    if loop["stopped_because"] == UNAVAILABLE:
        raise ReviewersUnavailable("the worker reports that its reviewers were unavailable, so "
                                   "no review ran")
    if launches is not None and loop["rounds"] >= 1 and launches < loop["rounds"]:
        raise ReviewersUnavailable(
            f"the agent's log shows {launches} successful launches of the reviewer agent for "
            f"{loop['rounds']} reported rounds, so no independent review ran", stage="agent_log")
    rounds = loop["rounds"]
    if rounds < 1:
        raise LoopError("no review round ran on the delivered series")
    if loop["stopped_because"] == "decision_needed":
        raise LoopError("the review loop stopped for a decision, so no series is delivered")
    digests = loop["round_digests"]
    if len(digests) != rounds:
        raise LoopError(f"the review loop names {len(digests)} reviewed series for {rounds} rounds")
    if not series_digest or digests[-1] != series_digest:
        raise LoopError("the last review round did not review the delivered series")
    if text_digest is not None and loop.get("text_digest") != text_digest:
        raise LoopError("the last review round did not review the delivered title and description")
    open_p0 = []
    for finding in loop["findings"]:
        title = finding["title"]
        if finding["round"] > rounds:
            raise LoopError(f"the finding {title!r} is of round {finding['round']}, after the "
                            f"last round {rounds}")
        closed = finding["closed_in_round"]
        if finding["status"] == "open" and closed is not None:
            raise LoopError(f"the finding {title!r} is open and closed in round {closed}")
        if finding["status"] in ("fixed", "withdrawn") and closed is None:
            raise LoopError(f"the finding {title!r} is {finding['status']} in no round")
        if closed is not None and closed > rounds:
            raise LoopError(f"the finding {title!r} is closed in round {closed}, after the "
                            f"last round {rounds}")
        if finding["severity"] != "P0":
            continue
        if finding["status"] in _OPEN:
            open_p0.append(title)
        elif closed <= finding["round"]:
            # Only the fresh reviewers of a later round close a P0 finding.
            raise LoopError(f"the P0 finding {title!r} of round {finding['round']} is closed "
                            f"in round {closed}, not by a later round")
    if open_p0:
        raise OpenP0(open_p0)
    return loop


def _launches(args: Any) -> int:
    """The reviewer children one ``subagent`` call asks for: the single
    ``agent``, or the entries of ``tasks``."""
    if not isinstance(args, dict):
        return 0
    asked = [args.get("agent")]
    if isinstance(args.get("tasks"), list):
        asked += [t.get("agent") for t in args["tasks"] if isinstance(t, dict)]
    return sum(1 for name in asked if name == "reviewer")


def _failed(event: dict) -> bool:
    """Whether the ``tool_execution_end`` ``event`` is an error result: flagged
    ``isError``, or a text that names an error as pi-subagents words one."""
    result = event.get("result")
    if event.get("isError") or (isinstance(result, dict) and result.get("isError")):
        return True
    content = result.get("content") if isinstance(result, dict) else None
    text = " ".join(c.get("text", "") for c in content or []
                    if isinstance(c, dict) and isinstance(c.get("text"), str)).lstrip()
    return bool(_ERROR_TEXT.match(text))


def reviewer_launches(log: str) -> int:
    """How many reviewer children the agent launched successfully, read from
    the JSON events of its stdio log: the ``reviewer`` agents asked for by
    every ``subagent`` tool call (``agent``, or the entries of ``tasks``)
    whose ``tool_execution_end`` is neither flagged ``isError`` nor an error
    text. Lines that are not events are ignored, and so is a timestamp before
    the JSON; the count is evidence only, never a verdict on the findings."""
    asked: dict[str, int] = {}
    done = 0
    for line in log.splitlines():
        start = line.find('{"type":"tool_execution_')
        if start < 0:
            continue
        try:
            event = json.loads(line[start:])
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("toolName") != "subagent":
            continue
        call = str(event.get("toolCallId"))
        if event.get("type") == "tool_execution_start":
            asked[call] = _launches(event.get("args"))
        elif event.get("type") == "tool_execution_end" and call in asked and not _failed(event):
            done += asked.pop(call)
    return done


def log_launches(path: Path | None) -> int | None:
    """``reviewer_launches`` of the log file ``path``, or ``None`` when there
    is no regular readable log: an absent log decides nothing."""
    try:
        if path is None or path.is_symlink() or not path.is_file():
            return None
        return reviewer_launches(path.read_text(errors="replace"))
    except OSError:
        return None


def _rounds(count: int) -> str:
    return f"{count} round" + ("" if count == 1 else "s")


def comment_body(loop: dict, head: str, upstream: str | None = None) -> str:
    """The comment on the commit the worker pushed: a line on the review, what
    to do, one bullet per finding, and the detail and the reviewers' summary
    in a collapsed block. The loop and its findings are inert text; every
    text is bounded by the schema, fenced, and made free of mentions; the
    findings are at most 10."""
    from pipeline import handoff

    stopped = {"clean": "no reviewer found a problem worth fixing",
               "optional_only": "only optional notes were left",
               "cap_reached": "the cap of 3 rounds was reached",
               "deadline": "no time was left for another round",
               "decision_needed": "a decision was needed",
               UNAVAILABLE: "the reviewers were unavailable"}.get(loop["stopped_because"],
                                                                loop["stopped_because"])
    findings = loop["findings"]
    unresolved = [f for f in findings if f["status"] in _OPEN]
    lines = [f"Patch `{head[:12]}` was reviewed in {_rounds(loop['rounds'])} of fresh reviewers: "
             f"{stopped}.", "",
             "**Your action:** " + ("Read the findings left open, below."
                                    if unresolved else "Nothing to do."), ""]
    for f in unresolved[:5]:
        lines.append(f"- **{f['severity']}**, round {f['round']}, {f['status']}: "
                     + handoff._code(f["title"], 150))
    fixed = len(findings) - len(unresolved)
    if fixed:
        lines.append(f"- {fixed} finding{'' if fixed == 1 else 's'} fixed or withdrawn before the push.")
    if findings:
        lines.append("")
    more = []
    for f in findings:
        status = f["status"] + (f" in round {f['closed_in_round']}" if f["closed_in_round"] else "")
        if f["detail"] or f["resolution"]:
            more += [f"**{f['severity']}**, round {f['round']}, {status}: "
                     f"{handoff._code(f['title'], 150)}", ""]
            if f["detail"]:
                more += [*handoff._fenced(f["detail"]), ""]
            if f["resolution"]:
                more += ["What became of it:", "", *handoff._fenced(f["resolution"]), ""]
    lines += ["<details>", "<summary>Findings and summary</summary>", "", *more,
              "The reviewers' summary:", "", *handoff._fenced(loop["summary"]), "", "</details>", "",
              COMMENT_MARKER.format(head)]
    # Every issue and pull request is named in full: a `#N` is in
    # ``upstream``, the project the patch is for.
    return comment_links.link_references(handoff.neutralize_mentions("\n".join(lines))[0], upstream)


def comment(api: Any, fork: str, head: str, body: str) -> str:
    """Post ``body`` on commit ``head`` of ``fork`` once: a comment of the App
    that carries the marker of the commit is found instead of posted again.
    Returns ``posted`` or ``found``."""
    marker = COMMENT_MARKER.format(head)
    page = 1
    while True:
        items = api.call("GET", f"/repos/{fork}/commits/{head}/comments?per_page=100&page={page}") \
            or []
        for item in items:
            if (item.get("user") or {}).get("login") == COMMENT_AUTHOR \
                    and marker in (item.get("body") or ""):
                return "found"
        if len(items) < 100:
            break
        page += 1
    # One attempt: a retry after a lost answer could post the comment twice.
    api.call("POST", f"/repos/{fork}/commits/{head}/comments", {"body": body}, attempts=1)
    return "posted"


def main(argv: list[str] | None = None) -> int:
    import re

    from scripts import review_response

    parser = argparse.ArgumentParser(prog="python -m scripts.review_loop")
    sub = parser.add_subparsers(dest="command", required=True)
    c = sub.add_parser("comment", help="post the summary of the review loop on the pushed commit")
    c.add_argument("--task", type=Path, required=True)
    c.add_argument("--report", type=Path, required=True)
    c.add_argument("--fork", required=True)
    c.add_argument("--head", required=True)
    args = parser.parse_args(argv)
    token = os.environ.pop("UPSTREAMING_FORK_TOKEN", None)
    if not re.fullmatch(r"riseproject-upstreaming/[A-Za-z0-9_.-]+", args.fork) \
            or not re.fullmatch(r"[0-9a-f]{40}", args.head) or not token:
        print("no review loop comment: bad fork, bad head or no token", file=sys.stderr)
        return 1
    # The post is made once and never retried: a failure is only logged.
    try:
        task = json.loads(args.task.read_text())
        report = worker_report.check_path(task, args.report)
        loop = check(report, series_digest=None, delivers_series=False)
        if loop is None:
            print("no review loop to post")
            return 0
        loop = worker_report.clean_tree(loop)
        print(comment(review_response.Api(token), args.fork, args.head,
                      comment_body(loop, args.head, task.get("upstream"))))
    except Exception as error:  # noqa: BLE001 - never fails the publication
        print(f"the review loop comment was not posted: {worker_report.clean(str(error), 300)}",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
