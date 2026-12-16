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


# A GitHub reference: `owner/repo#N`, `owner/repo@sha`, `#N`, or `@login`.
_REF = (r"(?:(?P<repo>[A-Za-z0-9][\w.-]*/[A-Za-z0-9_.-]+)(?:#(?P<number>\d+)|@(?P<sha>[0-9a-f]{7,40}))"
        r"|#(?P<local>\d+)|@(?P<login>[A-Za-z0-9](?:-?[A-Za-z0-9]){0,38}))")
_WHOLE_REF = re.compile(_REF + r"\Z")
_SKIP_REF = re.compile(
    r"(?P<link>\[[^\]\n]*\]\([^)\s]*\))|(?P<comment><!--.*?-->)|(?P<url>" + _URL.pattern + r")"
    r"|(?P<ticks>`+)(?P<code>[^\n]*?)(?<!`)(?P=ticks)(?!`)"
    r"|(?<![\w`/.@&#-])(?P<bare>(?:[A-Za-z0-9][\w.-]*/[A-Za-z0-9_.-]+#\d+|#\d+))(?![\w-])")


def reference_url(ref: str, repo: str | None = None) -> str | None:
    """The GitHub page of ``ref``, or None when it is not a reference, or is
    ``#N`` and no repository ``repo`` says where it is."""
    m = _WHOLE_REF.match(ref)
    if not m:
        return None
    if m.group("number"):
        # GitHub sends an issue URL of a pull request to the pull request.
        return f"https://github.com/{m.group('repo')}/issues/{m.group('number')}"
    if m.group("sha"):
        return f"https://github.com/{m.group('repo')}/commit/{m.group('sha')}"
    if m.group("local"):
        return f"https://github.com/{repo}/issues/{m.group('local')}" if repo else None
    return f"https://github.com/{m.group('login')}"


def issue_link(repo: str, number: int, kind: str = "issues") -> str:
    """Issue or pull request ``number`` of ``repo`` (``owner/repo``) as a full
    link: the text names the repository as well as the number, so it reads
    the same wherever it is posted. ``kind`` is ``issues`` or ``pull``."""
    return f"[`{repo}#{int(number)}`](https://github.com/{repo}/{kind}/{int(number)})"


# The text of a Markdown link that names an issue or pull request by its
# number alone: `#N`, or `#N` in a code span.
_SHORT_TEXT = re.compile(r"`?#\d+`?")
_ISSUE_PAGE = re.compile(r"https://github\.com/([A-Za-z0-9][\w.-]*/[A-Za-z0-9_.-]+)/(?:pull|issues)/(\d+)")


def _refs(repo: str | None):
    def swap(match: re.Match) -> str:
        if match.group("link"):
            # A link whose text is only `#N` takes the full name of its page.
            text, target = match.group("link")[1:-1].split("](", 1)
            page = _ISSUE_PAGE.fullmatch(target)
            if page and _SHORT_TEXT.fullmatch(text):
                return f"[`{page.group(1)}#{page.group(2)}`]({target})"
            return match.group(0)
        ref = match.group("bare") or (match.group("code") if match.group("ticks") == "`" else None)
        url = reference_url(ref, repo) if ref else None
        if not url:
            # A bare `#N` of no known repository goes in a code span, so that
            # GitHub does not link it to the repository the text is posted in.
            return f"`{ref}`" if match.group("bare") else match.group(0)
        whole = _WHOLE_REF.match(ref)
        if whole.group("local"):
            ref = f"{repo}#{whole.group('local')}"
        return f"[`{ref}`]({url})"
    return lambda line: _SKIP_REF.sub(swap, line)


LEDGER_REPO = "riseproject-dev/porting-agent"
LEDGER_BRANCH = "main"
# A record identifier (``common.safe_id``) standing as a word of its own, or
# held whole in a code span; links, URLs and HTML comments are left alone.
_SKIP_ID = re.compile(
    r"(?P<link>\[[^\]\n]*\]\([^)\s]*\))|(?P<comment><!--.*?-->)|(?P<url>" + _URL.pattern + r")"
    r"|`(?P<code>[^`\n]*)`"
    r"|(?<![\w./`-])(?P<bare>[A-Za-z0-9][\w.-]*[A-Za-z0-9_])(?![\w-]|\.[\w-])")


def evidence_url(evidence_id: str) -> str:
    """The page of the evidence record ``evidence_id`` in the ledger."""
    return f"https://github.com/{LEDGER_REPO}/blob/{LEDGER_BRANCH}/.state/evidence/{evidence_id}.json"


def link_evidence(text: str, evidence_ids) -> str:
    """``text`` with each identifier of an evidence record in
    ``evidence_ids`` outside a fenced block, a Markdown link, a URL and an
    HTML comment made a code span linked to the record in the ledger: a bare
    identifier, and a code span that holds exactly one."""
    known = set(evidence_ids)
    if not known:
        return text

    def swap(match: re.Match) -> str:
        name = match.group("bare") or match.group("code")
        if name is None or name not in known:
            return match.group(0)
        return f"[`{name}`]({evidence_url(name)})"
    return _outside_fences(text, lambda line: _SKIP_ID.sub(swap, line))


def link_references(text: str, repo: str | None = None) -> str:
    """``text`` with each GitHub reference outside a fenced block and an HTML
    comment made a code span linked to its page, so a reader can open it
    while the comment links, notifies and cross-references nothing: a code
    span that holds exactly ``owner/repo#N``, ``owner/repo@sha``, ``#N`` or
    ``@login``, and a bare ``owner/repo#N`` or ``#N``. An issue or pull
    request is always named in full, ``owner/repo#N``: ``#N`` is in ``repo``
    (``owner/repo``), and a bare ``#N`` is put in a code span, linked to
    nothing, when no ``repo`` is given. A Markdown link whose text is only
    ``#N`` takes the full name of the issue or pull request it links."""
    return _outside_fences(text, _refs(repo))
