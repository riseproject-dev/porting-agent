# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The links footer of a tracking issue description: the development PR and
the upstream PR of its contribution.

The footer is a view of the record, appended after the description the human
wrote, between two HTML comment markers. Only the marked block is ever
written: the text before it is kept byte for byte. Every reader of the
description that compares it with the one frozen at intake, or parses it
(the steering collection, intake, the frozen task context), reads it with the
footer stripped (``strip``), so the footer never reads as a human edit of the
description.
"""
from __future__ import annotations

import re

START = "<!-- porting-agent:links -->"
END = "<!-- /porting-agent:links -->"
# What separates the footer from the description; stripped with it.
SEPARATOR = "\n\n"

_BLOCK = re.compile(re.escape(SEPARATOR) + "?" + re.escape(START) + ".*?" + re.escape(END),
                    re.DOTALL)
_NUMBER = re.compile(r"[1-9][0-9]{0,9}")
_REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}")


def strip(body: str) -> str:
    """The description without its links footer. Only complete blocks (both
    markers) are removed, with the separator before them; a block a human
    broke is kept as their text."""
    return _BLOCK.sub("", body or "")


def _pr_url(repo, number) -> str | None:
    if not isinstance(repo, str) or not _REPO.fullmatch(repo) or ".." in repo:
        return None
    if isinstance(number, bool) or not _NUMBER.fullmatch(str(number)):
        return None
    return f"https://github.com/{repo}/pull/{int(number)}"


def links(record: dict) -> list[tuple[str, str]]:
    """The links the record names, in order: the development PR on the fork,
    then the upstream PR."""
    out = []
    fork = record.get("fork") or {}
    dev = _pr_url(fork.get("name"), fork.get("pr_number"))
    if dev:
        out.append(("Development PR", dev))
    upstream_pr = record.get("upstream_pr") or {}
    up = _pr_url((record.get("upstream") or {}).get("full_name"), upstream_pr.get("number"))
    if up:
        out.append(("Upstream PR", up))
    return out


def block(record: dict) -> str | None:
    """The footer the record maps to; ``None`` when it names no PR."""
    found = links(record)
    if not found:
        return None
    rows = "\n".join(f"- {label}: {url}" for label, url in found)
    return f"{START}\n\n---\n\n{rows}\n\n{END}"


def with_footer(body: str | None, record: dict) -> str:
    """``body`` with its footer replaced by the one of ``record``: the text
    outside the footer is kept unchanged."""
    text = strip(body or "")
    footer = block(record)
    return text if footer is None else text + SEPARATOR + footer
