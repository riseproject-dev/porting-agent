# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""What GitHub says about one tracking issue, read once per tick.

``Status`` is a ``collect.Api`` that asks GitHub for each URL once: the
first step of an issue's tick reads through it, and every later step that
asks for the same URL gets the answer already read, a failed read included.
A step that needs something the first one could not know of (the log of a job
that failed) reads it through the same client. What writes to GitHub never
relies on it: an effect reads GitHub itself right before and after its write,
and ``forget`` drops every answer once an effect was made.

``record`` is what is saved, as ``.state/github/issue-<number>.json``: the
answers of the first step, without the fields that change while nothing
happened (counters) or say nothing (links to the API). It holds no time of
its own, so it changes only when GitHub does. Its text is written by anyone:
untrusted data, never instructions.
"""

from __future__ import annotations

import copy
from typing import Any

from pipeline import collect, issue_status
from pipeline.common import FORK_ORG
from pipeline.state import SECRET_PATTERNS

KIND = "github"
# What is saved of a repository and of an account named in an answer.
_REPOSITORY = ("id", "full_name", "default_branch", "fork", "archived", "parent")
_ACCOUNT = ("id", "login", "type")
# Fields of an answer that are not saved, beside every API link (``*_url``
# and ``url``, but ``html_url``) and every counter (``*_count``).
_DROPPED = frozenset({
    "url", "_links", "node_id", "gravatar_id", "reactions", "performed_via_github_app",
    "permissions", "pushed_at", "watchers", "forks", "open_issues", "size", "topics", "license",
    "sub_issues_summary", "issue_dependencies_summary",
    # Long, and read again where it is used: diffs, job steps, file contents.
    "patch", "diff_hunk", "steps", "content"})


def status_id(number: int) -> str:
    return f"issue-{int(number)}"


def slim(value: Any) -> Any:
    """``value`` as it is saved."""
    if isinstance(value, str):
        for pattern in SECRET_PATTERNS:
            value = pattern.sub("[redacted]", value)
        return value
    if isinstance(value, list):
        return [slim(item) for item in value]
    if isinstance(value, dict):
        if "full_name" in value and "owner" in value:
            return {key: slim(value[key]) for key in _REPOSITORY if key in value}
        if "login" in value and "type" in value:
            return {key: value[key] for key in _ACCOUNT if key in value}
        return {key: slim(item) for key, item in value.items()
                if key not in _DROPPED and not key.endswith("_count")
                and (key == "html_url" or not key.endswith("_url"))
                # The notes of a release.
                and not (key == "body" and "tag_name" in value)}
    return value


def _saved(path: str, answer: Any) -> Any:
    """The answer to the read of ``path`` as it is saved. A listing of the
    pull requests of a repository is saved without the ones of others: only
    those from a fork of the pipeline are looked for in it."""
    if "/pulls?" in path and isinstance(answer, list):
        answer = [pr for pr in answer if isinstance(pr, dict) and str(
            ((pr.get("head") or {}).get("repo") or {}).get("full_name")
        ).startswith(f"{FORK_ORG}/")]
    return slim(answer)


class Status(collect.Api):
    """The reads of one tracking issue, each made once. Used by one thread."""

    def __init__(self, live: collect.Api):
        self.token, self.base = live.token, live.base
        self.live = live
        self._answers: dict[tuple[str, str], Any] = {}
        self._pypi: dict[str, Any] = {}

    def _once(self, answers: dict, key: Any, read) -> Any:
        if key not in answers:
            try:
                answers[key] = read()
            except collect.CollectError as error:
                answers[key] = error
        answer = answers[key]
        if isinstance(answer, collect.CollectError):
            raise answer
        return copy.deepcopy(answer)

    def _request(self, url: str, api_version: str = "2022-11-28") -> tuple[Any, dict]:
        return self._once(self._answers, (url, api_version),
                          lambda: self.live._request(url, api_version))

    def get_bytes(self, path: str, **kwargs: Any) -> bytes:
        return self.live.get_bytes(path, **kwargs)

    def get_tail(self, path: str, **kwargs: Any) -> tuple[bytes, int, bool]:
        return self.live.get_tail(path, **kwargs)

    def pypi(self, distribution: str) -> dict | None:
        """``collect.pypi_project``, asked once. PyPI is not saved."""
        return self._once(self._pypi, distribution, lambda: collect.pypi_project(distribution))

    def forget(self) -> None:
        """Ask GitHub again for everything: it was written to."""
        self._answers.clear()

    def record(self, number: int, issue: dict | None, settled_runs: set[str],
               board_item: dict | issue_status.StatusError | None = None) -> dict:
        """The state record of everything read so far. ``issue`` is the
        tracking issue (``None`` when it was deleted, or not read because its
        contribution ended), ``settled_runs`` the ids of the task runs no
        later tick has to read, and ``board_item`` the issue on the project
        (``issue_status.read_board_item``), or why it could not be read."""
        if isinstance(board_item, issue_status.StatusError):
            board_item = {"error": board_item.code or "unreadable"}
        reads: dict[str, Any] = {}
        for (url, _version), answer in self._answers.items():
            path = url.removeprefix(self.base)
            reads[path] = {"error": answer.status or "unreadable"} \
                if isinstance(answer, collect.CollectError) else {"body": _saved(path, answer[0])}
        return {"schema_version": 1, "status_id": status_id(number), "issue_number": number,
                "issue": slim(issue), "board_item": board_item, "reads": reads,
                "settled_runs": sorted(settled_runs, key=int)}
