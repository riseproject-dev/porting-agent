# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Links in the comments the pipeline posts are Markdown links with a short
readable text, never a bare URL or an autolink."""
from __future__ import annotations

import re
from urllib.parse import urlsplit

_URL = re.compile(r"https?://[^\s<>`()\[\]]+")
# What is left alone: a Markdown link, an HTML comment, a code span.
_SKIP = re.compile(r"(\[[^\]\n]*\]\([^)\s]*\))|(<!--.*?-->)|(`[^`\n]*`)|(" + _URL.pattern + ")")
_FENCE = re.compile(r"^\s*(`{3,}|~{3,})")


def label(url: str) -> str:
    """A short readable text for ``url``."""
    parts = urlsplit(url)
    path = [p for p in parts.path.split("/") if p]
    if parts.netloc == "github.com" and len(path) >= 2:
        repo = f"{path[0]}/{path[1]}"
        if len(path) >= 4 and path[2] in ("pull", "issues") and path[3].isdigit():
            return f"{repo}#{path[3]}"
        if len(path) >= 4 and path[2] == "commit":
            return f"{repo}@{path[3][:7]}"
        if len(path) >= 3 and path[2] == "blob":
            return path[-1]
        if len(path) >= 5 and path[2] == "actions" and path[3] == "runs":
            return f"run {path[4]}"
        if len(path) == 2:
            return repo
        return f"{repo}/{path[-1]}"
    if parts.netloc == "pypi.org" and len(path) >= 2 and path[0] == "project":
        return f"{path[1]} on PyPI"
    return parts.netloc + ("/" + path[-1] if path else "")


def link(url: str, text: str | None = None) -> str:
    return f"[{text or label(url)}]({url})"


def _line(line: str) -> str:
    def swap(match: re.Match) -> str:
        bare = match.group(4)
        if not bare:
            return match.group(0)
        url = bare.rstrip(".,;:!?'\"")
        return link(url) + bare[len(url):]
    return _SKIP.sub(swap, line)


# A GitHub mention: `@user` or `@org/team`, not inside a word, an email
# address, or an action reference such as `actions/checkout@v4`.
_MENTION = re.compile(r"(?<![\w`@/.-])@[A-Za-z0-9](?:-?[A-Za-z0-9]){0,38}(?:/[A-Za-z0-9][\w.-]*)?(?![\w-])")
_SKIP_MENTION = re.compile(r"(\[[^\]\n]*\]\([^)\s]*\))|(<!--.*?-->)|(`[^`\n]*`)|(" + _MENTION.pattern + ")")


def _quiet(line: str) -> str:
    def swap(match: re.Match) -> str:
        if match.group(4):
            return f"`{match.group(4)}`"
        if match.group(1):
            # The text of a link is quieted too; its target is left alone.
            text, target = match.group(1)[1:].split("](", 1)
            return f"[{_quiet(text)}]({target}"
        return match.group(0)
    return _SKIP_MENTION.sub(swap, line)


def _outside_fences(text: str, change) -> str:
    """``text`` with ``change`` applied to each line outside a fenced block."""
    out, fence = [], None
    for line in text.split("\n"):
        mark = _FENCE.match(line)
        if fence is None and mark:
            fence = mark.group(1)
        elif fence is not None and mark and mark.group(1)[0] == fence[0] \
                and len(mark.group(1)) >= len(fence) and not line.strip().strip(fence[0]):
            fence = None
        elif fence is None:
            line = change(line)
        out.append(line)
    return "\n".join(out)


def linkify(text: str) -> str:
    """``text`` with each bare URL outside a fenced block, a code span, an
    HTML comment, and a Markdown link made a Markdown link."""
    return _outside_fences(text, _line)


def quiet_mentions(text: str) -> str:
    """``text`` with each bare GitHub mention outside a fenced block, a code
    span, an HTML comment, and a Markdown link put in a code span, so the
    comment names the person without notifying them."""
    return _outside_fences(text, _quiet)
