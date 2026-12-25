# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The handoff effects: building the upstream branch and the submission
package.

`/upstreaming submit-upstream` (``submit_upstream``) authorizes the review of
the exact candidate head and a deterministic preparation. Development
happens on ``riscv64-dev``; nothing here changes it, and the development PR
is never closed. After the submission rewrite task, which reviews its own
series, and its trusted check (``submission``,
``accept_submission_rewrite``), the controller makes one remote effect in
each of two steps of ``handoff.preparing``, itself and in its own pass
(``effects``):

* the upstream branch (``build_upstream_branch``), once a rewrite is
  accepted and until a clean head is recorded: the
  reviewed series is rebuilt on the frozen base and checked again with no
  credential, each of its commits is created again through the Git Data API
  of the fork, which GitHub signs, and ``riscv64`` is created at the signed
  head, or replaced under an exact-head lease, never while a pull request
  is open from it, and read back. The signed head is the clean head.
* the submission package (``post_package``), once the tests of the clean
  head passed: one App-authored
  tracking-issue comment carries the submission package (the reviewed title
  and description, and a prefilled compare link from ``riscv64``) and is
  read back. It is posted only while ``riscv64`` still resolves to the clean
  head; a moved branch returns the contribution to development
  (``return_for_repair``).

Each effect reads first, writes only what is absent, and reads back: a
branch that already holds the reviewed series signed, or a package comment
found by its marker, is recorded and nothing is written. A failed or unclear call
raises, takes no row, and the next pass starts again from the read.

The upstream PR itself is opened by a human under their own identity from
the package; ``matching_upstream_prs`` is the read-only discovery filter that
verifies it. No credential that can write upstream is used anywhere.

Nothing in this module decides a lifecycle transition: the controller folds
the outcome of each effect, and the CI and PR observation takes the
observation rows.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import subprocess
import tempfile
import urllib.parse
import zipfile
from pathlib import Path
from typing import Any, Callable

from pipeline import collect, comment_links, isolation, lifecycle
from pipeline.branches import DEV_REF, UPSTREAM_REF
from pipeline.common import CONTROL_REPO, DEBUG_PREFIX

APP_LOGIN = "riseproject-dev[bot]"
_SHA = re.compile(r"^[0-9a-f]{40}$")

# Bounds of the submission package. The title and the description are posted
# in full in the comment, so a link that would be longer than ``MAX_URL``
# carries the title only and the comment says to paste the description.
MAX_TITLE = 120
MAX_BODY = 12000
MAX_URL = 8000
MAX_COMMENT = 60000
MAX_COMMITS = 50


class HandoffError(RuntimeError):
    """A failed or unclear call of an effect: no row is taken, the pass is
    counted in `github_failures`, and the next pass reads again."""


class HandoffInvalid(HandoffError):
    """The reviewed series does not rebuild to the reviewed head, or the lease
    on `riscv64` conflicts: the contribution returns to development."""


class HandoffMoved(HandoffError):
    """`riscv64` of the fork does not resolve to the clean head before the
    package is posted: nothing is posted, and the contribution returns to
    development."""


class HandoffBlocked(HandoffError):
    """`riscv64` may not be written: a pull request is open from it (upstream
    or in the fork), `riscv64-dev` is missing, or the record does not develop
    on `riscv64-dev`. It is not written, and a human decides."""


def submission_marker(record: dict) -> str:
    approval = record["handoff_approval"]
    return (f"<!-- upstreaming-submission:{record['contribution_id']}:r{approval['revision']}:"
            f"{record['clean_head_sha']} -->")


def accepted_rewrite(record: dict, evidence: dict) -> dict:
    """The accepted submission rewrite the record names, checked: the rewrite
    of the approved head on the frozen base that passed the trusted check,
    its review loop included."""
    eid = record.get("submission_rewrite_id")
    review = evidence.get(eid or "")
    data = (review or {}).get("data") or {}
    approval = record.get("handoff_approval") or {}
    if not review or review.get("kind") != "submission_rewrite" \
            or review.get("contribution_id") != record["contribution_id"] \
            or data.get("verdict") != "pass" or data.get("approved_head") != approval.get("head") \
            or data.get("base_sha") != record["upstream"].get("base_sha") \
            or not _SHA.match(str(data.get("head") or "")) \
            or not _SHA.match(str(data.get("clean_tree") or "")) \
            or not re.fullmatch(r"[0-9a-f]{64}", str(data.get("series_digest") or "")) \
            or not isinstance(data.get("commits"), list) or not data["commits"] \
            or len(data["commits"]) > MAX_COMMITS \
            or not re.fullmatch(r"[1-9][0-9]{0,19}", str((data.get("artifact") or {}).get("run_id"))) \
            or not isinstance((data.get("artifact") or {}).get("artifact_id"), int) \
            or data["artifact"]["artifact_id"] <= 0:
        raise lifecycle.TransitionError(f"no accepted submission rewrite {eid} of the approved head")
    return review


# The worker's publication artifact, which holds the rewritten series, is
# kept this long unless the repository variable
# GH_AW_DEFAULT_ARTIFACT_RETENTION_DAYS, which the generated worker lock
# uses instead, sets another number of days; the controller's workflow hands
# that variable to the tick as RETENTION_ENV. A rewrite expires at the
# earliest of the expiry GitHub reported for its artifact (recorded as
# ``artifact.expires_at`` of the rewrite evidence) and the retention after it
# was collected; it is treated as expired a day before (half the retention,
# for a retention of one day).
ARTIFACT_RETENTION_DAYS = 30
EXPIRY_MARGIN_DAYS = 1
RETENTION_ENV = "UPSTREAMING_ARTIFACT_RETENTION_DAYS"


def artifact_retention_days() -> int:
    """The days the publication artifact is kept: the value the workflow
    hands over from the repository variable when it is a number of days
    GitHub accepts (1 to 400), else the default of 30 days (an unset
    variable, or 0, which keeps an artifact for the repository's default)."""
    value = str(os.environ.get(RETENTION_ENV) or "").strip()
    if re.fullmatch(r"[0-9]{1,3}", value) and 1 <= int(value) <= 400:
        return int(value)
    return ARTIFACT_RETENTION_DAYS


def rewrite_expired(record: dict, evidence: dict, now) -> bool:
    """Whether the publication artifact of the record's accepted rewrite has
    expired or expires within a day (``expire_submission_rewrite``). It
    expires at the earliest of the expiry GitHub reported for it
    (``artifact.expires_at`` of its evidence, when present and valid) and the
    effective retention (``artifact_retention_days``) after it was collected;
    a rewrite recorded without a reported expiry uses the retention only."""
    from datetime import datetime, timedelta

    rewrite = evidence.get(record.get("submission_rewrite_id") or "") or {}
    collected = rewrite.get("collected_at")
    if not collected:
        return False
    now = now if isinstance(now, datetime) else datetime.fromisoformat(str(now))
    retention = timedelta(days=artifact_retention_days())
    expiry = datetime.fromisoformat(collected) + retention
    reported = ((rewrite.get("data") or {}).get("artifact") or {}).get("expires_at")
    try:
        if reported:
            expiry = min(expiry, datetime.fromisoformat(str(reported).replace("Z", "+00:00")))
    except ValueError:
        pass
    return now >= expiry - min(timedelta(days=EXPIRY_MARGIN_DAYS), retention / 2)


def approval(record: dict, *, command_id: str, actor: dict, head: str) -> dict:
    """The ``handoff_approval`` ``submit_upstream`` records: the command, its
    actor, the exact revision and head, and the evidence the approval saw."""
    evidence = [i for i in (record.get("last_ci_evidence_id"), record.get("plan_evidence_id")) if i]
    return {"command_id": command_id, "actor": {"id": actor["id"], "login": actor["login"]},
            "head": head, "revision": record["revision"], "evidence_ids": evidence}


# --------------------------------------------------------------------------
# The submission package (deterministic, from committed state and the exact
# clean commit series)


def _strip_comments(text: str) -> str:
    """``text`` without HTML comment openers and closers, removed until none
    is left, so no removal joins the rest into a new one (``<!<!---- ``)."""
    while True:
        out = text.replace("<!--", "").replace("-->", "").replace("--!>", "")
        if out == text:
            return out
        text = out


def _clean_block(text: Any, limit: int) -> str:
    """Untrusted multi-line text: credential patterns removed, no HTML
    comment that could fake a marker, bounded, Unix newlines."""
    value = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = []
    for line in value.split("\n"):
        cleaned = isolation.clean_text(line, 1000) if line.strip() else ""
        lines.append(_strip_comments(cleaned))
    out = "\n".join(lines).strip("\n")
    while "\n\n\n" in out:
        out = out.replace("\n\n\n", "\n\n")
    return out if len(out) <= limit else out[: limit - 3].rstrip() + "..."


def _line(text: Any, limit: int) -> str:
    return _strip_comments(isolation.clean_text(text or "", limit))


def _fence(text: str) -> str:
    longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
    return "`" * max(3, longest + 1)


def _code(text: Any, limit: int = 200) -> str:
    """Untrusted text as one inline code span. A backtick cannot close it, so
    nothing in it renders: no mention, no link, no image, no HTML."""
    value = _line(text, limit).replace("`", "'")
    return f"`{value}`" if value.strip() else "`(empty)`"


def _fenced(text: str, info: str = "text") -> list[str]:
    """Untrusted text as a fenced block, fenced by more backticks than it
    contains, so nothing in it renders."""
    fence = _fence(text)
    return [f"{fence}{info}", text, fence]


# A GitHub login: what the package may mention.
_LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")
# The at signs a mention could start with, and the entities that produce one.
_AT_SIGNS = "@\uff20\ufe6b"
_AT_ENTITY = re.compile(r"&(?:#0*(64|65312|65131)(?![0-9])|#[xX]0*(40|[fF][fF]20|[fF][eE]6[bB])(?![0-9A-Fa-f])"
                        r"|(commat)(?![A-Za-z0-9]));?")
# An at sign followed by a login or team character and not preceded by an
# ASCII letter or digit (an e-mail address keeps its at sign).
_AT_MENTION = re.compile(rf"(?<![A-Za-z0-9])([{_AT_SIGNS}])(?=[^\s\u2060])")
# The invisible character that keeps an at sign from starting a mention.
WORD_JOINER = "\u2060"


def _at_entity(match: re.Match) -> str:
    if match.group(3):
        return "@"
    value = int(match.group(1)) if match.group(1) else int(match.group(2), 16)
    return chr(value)


def neutralize_mentions(text: str) -> tuple[str, int]:
    """``text`` in which no at sign can start a mention, whatever the
    Markdown around it, so the upstream pull request that a human opens from
    it notifies nobody; and the number of changes.

    An HTML entity of an at sign is decoded first; then every at sign that is
    followed by any character other than white space or the word joiner (a
    character reference such as ``&#117;`` can decode to a login character)
    and not preceded by an ASCII letter
    or digit gets a word joiner (U+2060) after it. Code spans, fences,
    emphasis, and escapes are not parsed, so none of them can hide one."""
    decoded, entities = _AT_ENTITY.subn(_at_entity, text)
    out, breaks = _AT_MENTION.subn(lambda m: m.group(1) + WORD_JOINER, decoded)
    return out, entities + breaks


def _ci_jobs(ci: dict) -> tuple[list[str], list[str]]:
    """The distinct names of the executed, passed jobs of the evidence, and
    those of them that ran on riscv64."""
    names, riscv = [], []
    for job in (ci.get("ci") or {}).get("jobs") or []:
        if not job.get("executed") or job.get("conclusion") != "success":
            continue
        name = _line(job.get("name"), 200).replace("`", "'")
        if name and name not in names:
            names.append(name)
            labels = " ".join(job.get("runner_labels") or [])
            if "riscv" in labels or "riscv64" in name:
                riscv.append(name)
    return names, riscv


def compare_url(record: dict, *, title: str | None = None, body: str | None = None) -> str:
    fork_owner = record["fork"]["name"].split("/", 1)[0]
    base = urllib.parse.quote(record["upstream"]["base_ref"], safe="/")
    url = (f"https://github.com/{record['upstream']['full_name']}/compare/{base}..."
           f"{fork_owner}:{urllib.parse.quote(UPSTREAM_REF, safe='/')}")
    if title is None:
        return url
    query = "quick_pull=1&title=" + urllib.parse.quote(title, safe="")
    if body is not None:
        query += "&body=" + urllib.parse.quote(body, safe="")
    return f"{url}?{query}"


_FILES_LINE = "\0changed files\0"


def _files_line(files: list[str], shown: int) -> str:
    listed = ", ".join(_code(f) for f in files[:shown])
    rest = len(files) - shown
    if rest:
        noun = "file" if rest == 1 else "files"
        listed = f"{listed}, and {rest} more {noun}" if shown else f"{rest} {noun}"
    return f"- Changed files: {listed or 'none'}"


def _fit_files(template: str, files: list[str]) -> str:
    """The comment with its changed-file list, cut with the count of the
    files it leaves out when the whole list would not fit ``MAX_COMMENT``."""
    room = MAX_COMMENT - (len(template) - len(_FILES_LINE))
    shown = len(files)
    if len(_files_line(files, shown)) > room:
        low, high = 0, shown - 1  # the longest list that fits is in [low, high]
        while low < high:
            middle = (low + high + 1) // 2
            low, high = (middle, high) if len(_files_line(files, middle)) <= room else (low, middle - 1)
        shown = low
    comment = template.replace(_FILES_LINE, _files_line(files, shown), 1)
    if len(comment) > MAX_COMMENT:
        raise HandoffError(f"the submission package has {len(comment)} characters")
    return comment


def build_package(record: dict, *, plan: dict, ci: dict, review: dict, commits: list[dict],
                  files: list[str], retract_revision: int | None = None) -> dict:
    """The submission package for the record's clean head of `riscv64`.

    ``review`` is the accepted submission rewrite: its title and description
    were written after the project's pull request template and contributing
    instructions and passed the trusted check. ``commits`` are the commits
    of ``base..clean head`` (``sha``, ``message``), oldest first, which must be
    the reviewed series; ``files`` the changed paths. Everything is derived from them, the
    verified plan, the CI evidence of the clean head, and the record, so
    the same inputs give the same bytes.

    Every untrusted value (the plan's rules and paths, file names, commit
    messages, CI job names, the reviewed title and description) is in a code
    span or a fenced block of the comment, so none of it renders as a
    mention, a link, an image, or HTML; the only mention is the human who
    requested the submission. In the proposed title and description no at
    sign can start a mention (``neutralize_mentions``), so the upstream pull
    request notifies nobody. A changed-file list too long for the comment is
    cut with the count of the files it leaves out."""
    head = record["clean_head_sha"]
    if not commits or len(commits) > MAX_COMMITS:
        raise HandoffError(f"the clean series has {len(commits)} commits")
    data = (review or {}).get("data") or {}
    reviewed = [str(c.get("message") or "").rstrip("\n") for c in data.get("commits") or []]
    for commit in commits:
        if str(commit.get("message") or "").startswith(DEBUG_PREFIX):
            raise HandoffError(f"the clean series has a debug commit {commit.get('sha')}")
    if [str(c.get("message") or "").rstrip("\n") for c in commits] != reviewed:
        raise HandoffError("the clean series is not the reviewed series")
    title = _line(data.get("title"), MAX_TITLE) or "Add riscv64 support"
    title, title_changes = neutralize_mentions(title)
    body = _clean_block(data.get("body"), MAX_BODY)
    body, body_changes = neutralize_mentions(body)
    link = compare_url(record, title=title, body=body)
    body_in_link = len(link) <= MAX_URL
    if not body_in_link:
        link = compare_url(record, title=title)
    names, riscv = _ci_jobs(ci)
    fork = record["fork"]["name"]
    ci_head = (ci.get("ci") or {}).get("head_sha") or head
    testing = (f"{len(names)} required job{'s' if len(names) != 1 else ''} executed and passed"
               + (", including " + ", ".join(f"`{n}`" for n in riscv) if riscv else "")
               + (f" on `{ci_head}`" + (", the candidate head with the same tree"
                                         if ci_head != head else "")))
    approval = record["handoff_approval"]
    revision = retract_revision if retract_revision is not None else record["revision"]
    retract = f"/upstreaming retract-pr revision={revision} head={head}"
    upstream, base = record["upstream"]["full_name"], record["upstream"]["base_ref"]
    proposal = (plan.get("data") or {}).get("proposal") or {}
    rules = _line(proposal.get("contribution_rules"), 600)
    unchanged = [p for p in proposal.get("allowed_paths") or []
                 if not any(ch in str(p) for ch in "*?[") and p not in files][:10]
    login = str(approval["actor"]["login"])
    requester = f"@{login}" if _LOGIN.fullmatch(login) else _code(login, 40)
    dev = record["fork"].get("pr_number")
    lines = [
        f"**Submission package** for the clean head `{head}`, requested by {requester}.",
        "",
        f"**Your action:** Open the upstream pull request from the form below, under your own "
        f"account. First check that it shows exactly the head `{head}`, and read the title and "
        "description.",
        "",
        f"**[Open the prefilled pull request form]({link})**",
        "",
        "- Another head, or a change the series needs (a CHANGELOG entry, a sign-off)? Do not submit. "
        "Withdraw this package instead with this command:",
        "",
        "  ```text",
        f"  {retract}",
        "  ```",
        "",
        "- Do not add commits to the branch or edit files in the form.",
        "",
        "**Title**",
        "",
        *_fenced(title),
        "",
        "<details>",
        "<summary>Description</summary>",
        "",
        *_fenced(body, "markdown"),
        "",
        "</details>",
        "",
        "<details>",
        "<summary>Details</summary>",
        "",
        f"- Package for revision {approval['revision']}; the pipeline verifies the pull request by "
        "observation once it is open. No App opens it and the pipeline holds no credential that can "
        "write upstream.",
        f"- Upstream repository: {_code(upstream)} (id {_code(record['upstream'].get('repository_id'), 20)}), "
        f"base {_code(base)}",
        f"- Source: {_code(fork)} (id {_code(record['fork'].get('repository_id'), 20)}), "
        f"branch `{UPSTREAM_REF}`, built from the reviewed series of the approved head "
        f"`{approval['head']}` of `riscv64-dev`"
        + (f" (development PR [`{fork}#{int(dev)}`](https://github.com/{fork}/pull/{int(dev)}), "
           "which stays open)" if isinstance(dev, int) else ""),
        f"- Exact head: `{head}`",
        _FILES_LINE,
        f"- CI: {testing}. Checks: [commit {ci_head[:7]}](https://github.com/{fork}/commit/{ci_head})",
        f"- Approval: "
        f"{_code(approval['command_id'], 120)}; plan evidence: "
        f"{_code(record.get('plan_evidence_id'), 120)}; rewrite evidence: "
        f"{_code(record.get('submission_rewrite_id'), 120)}",
        f"- The `retract-pr` command names revision {revision}, the revision when the package was "
        "posted. A pause and its resume bump the revision: use the one in the latest entry on this "
        "issue.",
    ]
    if body_in_link:
        lines.append(f"- If GitHub refuses the link, open [the compare view]({compare_url(record)}) "
                     "and paste the title and description.")
    else:
        lines.append("- The description is too long for a link, so the form opens with the title "
                     f"only: paste the description. See [the compare view]({compare_url(record)}).")
    if title_changes or body_changes:
        lines.append("- Every at sign that could mention someone in the title and description has an "
                     "invisible word joiner (U+2060) after it, so the pull request notifies nobody "
                     "upstream. Edit them in the form only if a mention is intended.")
    if unchanged:
        lines.append(f"- The plan admitted {', '.join(_code(p) for p in unchanged)}, which the series "
                     "does not change: if the project expects a change there, withdraw the package.")
    lines.append("- If your account cannot open this pull request, another human who may post "
                 "`/upstreaming` commands here can open it from this package, but only "
                 f"one from {_code(fork)} `{UPSTREAM_REF}` is verified. Steps outside the "
                 "series (such as signing a CLA) are yours to do before you submit.")
    lines += [
        "- **Contribution policy** (from the verified plan):",
        "",
        *("  " + line if line else line for line in (_fenced(rules) if rules else ["None recorded."])),
        "",
        "</details>",
        "",
        submission_marker(record),
    ]
    # Every issue and pull request is named in full (`owner/repo#N`): the
    # comment is on the tracking issue, where a bare `#N` would name an
    # issue of the control repository. A `#N` is in the upstream.
    comment = _fit_files(comment_links.link_references("\n".join(lines), upstream), files)
    return {"title": title, "body": body, "link": link, "body_in_link": body_in_link,
            "comment": comment, "marker": submission_marker(record),
            "digest": hashlib.sha256(comment.encode()).hexdigest()}


# --------------------------------------------------------------------------
# Upstream PR discovery (read-only)


def normalize_pull(pr: dict) -> dict:
    """The fields of a GitHub pull request the discovery filter reads."""
    head, base, user = pr.get("head") or {}, pr.get("base") or {}, pr.get("user") or {}
    return {"id": pr.get("id"), "number": pr.get("number"), "url": pr.get("html_url"),
            "state": pr.get("state"), "merged": bool(pr.get("merged_at") or pr.get("merged")),
            "base_repository_id": (base.get("repo") or {}).get("id"), "base_ref": base.get("ref"),
            "head_repository_id": (head.get("repo") or {}).get("id"),
            "head_ref": head.get("ref"), "head_sha": head.get("sha"),
            "user": {"id": user.get("id"), "login": user.get("login"), "type": user.get("type")}}


def pull_mismatch(record: dict, pr: dict, authority, base_ref: str | None = None) -> str | None:
    """Why ``pr`` is not the upstream PR the package asked for, or ``None``.

    It must be open or merged, against the recorded upstream repository and
    the frozen base (or ``base_ref``, the name the upstream renamed it to),
    from the controlled fork ref, and authored by an authorized human (a
    ``User`` account whose id is in the command authority). Its head may be
    any commit: the repository and the branch identify the PR, and a human
    or a maintainer may have updated that branch from the base since the
    package was posted."""
    upstream, fork = record["upstream"], record.get("fork") or {}
    base = base_ref or upstream.get("base_ref")
    if pr.get("state") != "open" and not pr.get("merged"):
        return f"#{pr.get('number')} is closed without a merge"
    if pr.get("base_repository_id") != upstream.get("repository_id"):
        return f"#{pr.get('number')} is not against the upstream repository"
    if pr.get("base_ref") != base:
        return f"#{pr.get('number')} targets the base {pr.get('base_ref')!r}, not {base!r}"
    if pr.get("head_repository_id") != fork.get("repository_id"):
        return f"#{pr.get('number')} is not from the contribution fork"
    if pr.get("head_ref") != UPSTREAM_REF:
        return f"#{pr.get('number')} is from the branch {pr.get('head_ref')!r}, not {UPSTREAM_REF!r}"
    user = pr.get("user") or {}
    if user.get("type") != "User" or user.get("id") not in set(authority):
        return f"#{pr.get('number')} is not authored by an authorized human"
    return None


def matching_upstream_prs(record: dict, prs: list[dict], authority) -> tuple[list[dict], list[str]]:
    """The candidates that satisfy every filter, and why each other one does not."""
    matching, rejected = [], []
    for pr in prs:
        why = pull_mismatch(record, pr, authority)
        (rejected.append(why) if why else matching.append(pr))
    return matching, rejected


def renamed_base_candidates(record: dict, prs: list[dict], authority) -> list[dict]:
    """The candidates that satisfy every filter but the frozen base: they
    target another branch of the upstream repository. One of them is the
    upstream PR only once GitHub redirects the frozen base to its branch
    (``collect.base_redirect``)."""
    base = record["upstream"].get("base_ref")
    return [pr for pr in prs
            if isinstance(pr.get("base_ref"), str) and pr["base_ref"] and pr["base_ref"] != base
            and pull_mismatch(record, pr, authority, base_ref=pr["base_ref"]) is None]


def upstream_pr_value(pr: dict) -> dict:
    """The ``upstream_pr`` that ``verify_upstream_pr`` records."""
    return {"id": int(pr["id"]), "number": int(pr["number"]), "url": str(pr["url"]),
            "head_repository_id": int(pr["head_repository_id"]), "head_ref": pr["head_ref"],
            "head_sha": pr["head_sha"], "base_ref": pr["base_ref"],
            "registered_by": {"id": int(pr["user"]["id"]), "login": str(pr["user"]["login"])}}


def observation_key(observed_head: str | None, record: dict, rejected: list[str],
                    ambiguous: int) -> str | None:
    """A key of what the locked wait observed that does not satisfy
    ``verify_upstream_pr``, or ``None`` when there is nothing to record."""
    parts = []
    if observed_head != record.get("clean_head_sha"):
        parts.append(f"head:{observed_head}")
    parts += [f"pr:{why}" for why in sorted(rejected)]
    if ambiguous > 1:
        parts.append(f"ambiguous:{ambiguous}")
    if not parts:
        return None
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()[:24]


def mismatch_text(observed_head: str | None, record: dict, rejected: list[str],
                  ambiguous: int) -> str | None:
    """What the reminder states when the observation does not match."""
    notes = []
    if observed_head != record.get("clean_head_sha"):
        notes.append(f"the branch `{UPSTREAM_REF}` resolves to `{observed_head}`, not the "
                     "requested head")
    notes += rejected[:5]
    if ambiguous > 1:
        notes.append(f"{ambiguous} pull requests match; none is verified")
    return "; ".join(notes) or None


# --------------------------------------------------------------------------
# Verified receipts: the reconciler's independent readback


def _message(commit: dict) -> str:
    return str((commit.get("commit") or {}).get("message") or "")


ABSENT = "absent"


def upstream_branch_at(api: collect.Api, record: dict) -> str:
    """What `riscv64` of the recorded fork resolves to: its head, or
    ``ABSENT`` when the fork is read under its recorded id and has no branch
    of that name (deleted or renamed). Raises ``collect.CollectError`` when
    neither is established, so a failed read is never taken for a moved
    branch."""
    fork = record["fork"]
    try:
        head = collect.branch_head(api, fork["name"], UPSTREAM_REF)
    except collect.BranchRenamed:
        return ABSENT
    if head is not None:
        return head["head"]
    if collect.repository(api, fork["name"]).get("id") != fork["repository_id"]:
        raise collect.CollectError(f"{fork['name']} is not read under its recorded id")
    return ABSENT


def _git(repo: Path, *args: str, check: bool = True, input: bytes | None = None,
         extra_config: list[str] | None = None, env: dict | None = None) -> subprocess.CompletedProcess:
    from scripts import fork_push
    return fork_push._git(repo, *args, check=check, input=input, extra_config=extra_config, env=env)


def _out(p: subprocess.CompletedProcess) -> str:
    return p.stdout.decode().strip()


def rebuild_without_debug(work: Path, *, base: str, head: str) -> tuple[str, list[str]]:
    """The admitted series ``base..head`` without its ``{debug}`` commits,
    replayed with the App identity and the original dates, so the same
    series always gives the same head (the build of `riscv64` publishes it
    signed, ``build_upstream_branch``). Returns the clean head and the
    removed commits. Raises ``HandoffInvalid`` for a conflict, a merge, or
    a series with nothing left."""
    if _git(work, "merge-base", "--is-ancestor", base, head, check=False).returncode:
        raise HandoffInvalid("the head does not descend from the base")
    if _out(_git(work, "rev-list", "--merges", f"{base}..{head}")):
        raise HandoffInvalid("the series has a merge commit")
    series = [s for s in _out(_git(work, "rev-list", "--reverse", f"{base}..{head}")).split() if s]
    if len(series) > MAX_COMMITS:
        raise HandoffInvalid(f"the series has {len(series)} commits")
    removed, parent = [], base
    for sha in series:
        subject = _out(_git(work, "log", "-1", "--format=%s", sha))
        if subject.startswith(DEBUG_PREFIX):
            removed.append(sha)
            continue
        first = _out(_git(work, "rev-parse", f"{sha}^"))
        if first == parent:
            tree = _out(_git(work, "rev-parse", f"{sha}^{{tree}}"))
        else:
            merged = _git(work, "merge-tree", "--write-tree", f"--merge-base={first}", parent, sha,
                          check=False)
            if merged.returncode:
                raise HandoffInvalid(f"{sha[:12]} does not apply without the debug commits")
            tree = merged.stdout.decode().split("\n", 1)[0].strip()
        message = _git(work, "show", "-s", "--format=%B", sha).stdout
        dates = {"GIT_AUTHOR_DATE": _out(_git(work, "show", "-s", "--format=%aI", sha)),
                 "GIT_COMMITTER_DATE": _out(_git(work, "show", "-s", "--format=%cI", sha))}
        parent = _out(_git(work, "commit-tree", tree, "-p", parent, input=message, env=dates))
    if not removed:
        return head, []
    if parent == base:
        raise HandoffInvalid("nothing is left once the debug commits are removed")
    return parent, removed


def upstream_branch_blocked(read_api: collect.Api, record: dict) -> str | None:
    """Why `riscv64` may not be written now (``require_branch_intervention``),
    or ``None``: the record's development branch is not `riscv64-dev`,
    `riscv64-dev` is missing on the fork, or a pull request of the fork is
    open from `riscv64`."""
    fork = record.get("fork") or {}
    if fork.get("head_ref") != DEV_REF:
        return (f"the record's development branch is {fork.get('head_ref')!r}, not {DEV_REF!r}; "
                f"{UPSTREAM_REF} is not written")
    if collect.branch_head(read_api, fork["name"], DEV_REF) is None:
        return f"{DEV_REF} is missing on {fork['name']}; {UPSTREAM_REF} is not written"
    open_prs = collect.fork_pull_requests(read_api, fork, UPSTREAM_REF)
    if open_prs:
        return (f"a pull request of {fork['name']} is open from {UPSTREAM_REF}: "
                + ", ".join(f"{fork['name']}#{p.get('number')}" for p in open_prs[:5])
                + f"; {UPSTREAM_REF} is not written while it heads one")
    return None


def upstream_branch_plan(record: dict, evidence: dict) -> dict:
    """What the build of `riscv64` writes, from the record and its accepted
    rewrite: the fork, the frozen base, the approved head of `riscv64-dev`,
    the reviewed head, tree and series digest, and the publication artifact
    that holds the series. Raises ``TransitionError`` without an approval, a
    fork, or an accepted rewrite of the approved head."""
    approval = record.get("handoff_approval")
    fork = record.get("fork") or {}
    if not approval or not fork.get("name"):
        raise lifecycle.TransitionError("the upstream branch needs the approval and the fork")
    review = accepted_rewrite(record, evidence)
    data = review["data"]
    return {"fork": fork["name"], "base_sha": record["upstream"]["base_sha"],
            "approved": approval["head"], "commit": data["head"], "tree": data["clean_tree"],
            "digest": data["series_digest"], "run_id": str(data["artifact"]["run_id"]),
            "artifact_id": int(data["artifact"]["artifact_id"]), "review": data}


MAX_SERIES_BYTES = 4 * 1024 * 1024


def reviewed_series(read_api: collect.Api, plan: dict) -> bytes:
    """The reviewed series (``patches.mbox``), downloaded from the
    ``porting-publication`` artifact of the worker run the accepted rewrite
    names, as the artifact's API record shows, bounded, and with the digest
    of the rewrite. Raises ``HandoffInvalid`` for another artifact or
    another series and ``HandoffError`` when it cannot be read."""
    artifact = plan["artifact_id"]
    try:
        meta = read_api.get(f"/repos/{CONTROL_REPO}/actions/artifacts/{artifact}") or {}
    except collect.CollectError as error:
        raise HandoffError(f"the artifact of the rewritten series cannot be read: "
                           f"{isolation.clean_text(error, 200)}") from None
    if meta.get("id") != artifact or meta.get("name") != "porting-publication" \
            or str((meta.get("workflow_run") or {}).get("id")) != plan["run_id"]:
        raise HandoffInvalid("the reviewed series is not from the accepted rewrite's run")
    if meta.get("expired"):
        # Not a verdict on the series: the controller leads an expired
        # rewrite back to a fresh one (`expire_submission_rewrite`).
        raise HandoffError("the artifact of the rewritten series expired")
    try:
        raw = read_api.get_bytes(f"/repos/{CONTROL_REPO}/actions/artifacts/{artifact}/zip")
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            members = [m for m in archive.infolist()
                       if m.filename.rsplit("/", 1)[-1] == "patches.mbox" and not m.is_dir()]
            if len(members) != 1 or members[0].file_size > MAX_SERIES_BYTES:
                raise HandoffInvalid("the reviewed series is missing")
            data = archive.read(members[0])
    except (collect.CollectError, zipfile.BadZipFile, OSError) as error:
        raise HandoffError(f"the reviewed series cannot be downloaded: "
                           f"{isolation.clean_text(error, 200)}") from None
    if hashlib.sha256(data).hexdigest() != plan["digest"]:
        raise HandoffInvalid("the reviewed series does not match the accepted rewrite")
    return data


def check_upstream_series(record: dict, plan: dict, *, series: bytes, workdir: Path) -> dict:
    """Before any token is minted: rebuild the reviewed series in ``workdir``
    without any credential (``submission.reconstruct`` reads the public fork
    and upstream anonymously), run every check of the submission check
    again, and require the reviewed head, tree, and messages. Returns the
    head and whether the clean head needs its own CI (its tree is not the
    candidate head's), which is when a CI dispatch may be needed. Raises
    ``HandoffInvalid`` for a series that is not the reviewed one and
    ``HandoffError`` when the series cannot be fetched."""
    from scripts import fork_push, submission

    review = plan["review"]
    if hashlib.sha256(series).hexdigest() != plan["digest"]:
        raise HandoffInvalid("the reviewed series does not match the accepted rewrite")
    try:
        built = submission.reconstruct(
            workdir, fork=plan["fork"], upstream=record["upstream"]["full_name"],
            base=plan["base_sha"], approved=plan["approved"], mbox=series,
            scope_paths=list(record.get("scope_paths") or []), read_token=None)
    except submission.CheckError as error:
        raise HandoffError(f"could not fetch the series: {error}") from None
    except fork_push.PushRejected as error:
        raise HandoffInvalid(f"the reviewed series does not rebuild: {error}") from None
    messages = [c["message"] for c in built["commits"]]
    if built["head"] != plan["commit"] or built["tree"] != plan["tree"] \
            or built["clean_tree"] != plan["tree"] or built["problems"] \
            or messages != [str(c.get("message") or "").rstrip("\n")
                            for c in review.get("commits") or []]:
        raise HandoffInvalid("the reviewed series does not rebuild to the reviewed head: "
                             + "; ".join(built["problems"][:3]))
    return {"head": built["head"],
            "needs_ci": review.get("clean_tree") != review.get("candidate_tree")}


def verify_prepared(work: Path, plan: dict, series: bytes) -> str:
    """After the token is minted: the series still has the reviewed digest,
    and the repository ``check_upstream_series`` prepared holds the reviewed
    head with the reviewed tree. Nothing is fetched. Returns the head."""
    if hashlib.sha256(series).hexdigest() != plan["digest"]:
        raise HandoffInvalid("the reviewed series does not match the accepted rewrite")
    head = str(plan.get("commit") or "")
    found = _git(work, "rev-parse", "--verify", "--quiet", f"{head}^{{commit}}", check=False) \
        if _SHA.match(head) and (work / "HEAD").is_file() and (work / "objects").is_dir() \
        else None
    if found is None or found.returncode or _out(found) != head:
        raise HandoffError("the checked series is not prepared for the push")
    if _out(_git(work, "rev-parse", f"{head}^{{tree}}")) != plan.get("tree"):
        raise HandoffInvalid("the prepared head does not have the reviewed tree")
    return head


def signed_image(work: Path, plan: dict, head: str) -> bool:
    """Whether ``head`` is the reviewed series signed: one signed commit of
    the App on the frozen base for each reviewed commit, with its tree and
    message (``fork_push.signed_image_problem``). ``head`` is fetched from
    the public fork with no credential. Raises ``HandoffError`` when it
    cannot be fetched."""
    from scripts import fork_push

    if not _SHA.match(str(head or "")) or head == plan["commit"]:
        # The reviewed head itself is the unsigned series: it is replaced.
        return False
    try:
        fork_push._fetch(work, fork_push._url(plan["fork"]), head, {})
    except fork_push.PushRejected:
        return False
    except fork_push.PushInfraError as error:
        raise HandoffError(f"the upstream branch cannot be read: "
                           f"{isolation.clean_text(error, 200)}") from None
    return fork_push.signed_image_problem(work, start=plan["base_sha"], image=head,
                                          head=plan["commit"]) is None


def build_upstream_branch(record: dict, evidence: dict, *, read_api: collect.Api,
                          mint: Callable[[], str], series: bytes | None = None,
                          workdir: Path | None = None,
                          push: Callable[[Path, list[str], list[str]], subprocess.CompletedProcess]
                          | None = None,
                          dispatch: Callable[[str, str, dict], Any] | None = None,
                          wait: Callable[[float], None] | None = None) -> dict:
    """Create `riscv64` at the head of the reviewed series or replace it
    under an exact-head lease, never while a pull request is open from it;
    read it back.

    The reviewed ``patches.mbox`` is downloaded from the publication
    artifact of the accepted rewrite (``reviewed_series``, or ``series``),
    and the series is rebuilt and checked without any credential
    (``check_upstream_series``). Only then is `riscv64` read: a branch that
    already holds the reviewed series signed (``signed_image``) is recorded
    without a write, and without a token. Otherwise ``mint()`` mints the
    fork token, once; with it each reviewed commit is created again through
    the Git Data API of the fork, which GitHub signs under the App's
    identity (``fork_push.sign_series``), and the signed head is pushed
    under the lease. The token never fetches. `riscv64-dev` is only read.
    The clean head is the signed head: it has the reviewed trees and
    messages, and its own SHA.

    Raises ``HandoffInvalid`` (the series does not rebuild or cannot be
    signed, or the lease conflicts), ``HandoffBlocked`` (a pull request is open from the branch,
    or the development branch is missing) and ``HandoffError`` (a failed or
    unclear call); ``app_token.MintError`` leaves as it is."""
    from scripts import fork_push

    plan = upstream_branch_plan(record, evidence)
    review, fork = plan["review"], plan["fork"]
    if series is None:
        series = reviewed_series(read_api, plan)
    tmp = tempfile.TemporaryDirectory(prefix="upstreaming-handoff-") if workdir is None else None
    work = Path(tmp.name) / "repo" if tmp else workdir
    held: list[str] = []

    def fork_token() -> str:
        # Minted once for the build, just before its first write.
        if not held:
            held.append(mint())
        return held[0]

    try:
        check_upstream_series(record, plan, series=series, workdir=work)
        built = {"head": verify_prepared(work, plan, series)}
        # The checks before the effect. `riscv64` is the upstream branch only
        # once development is on `riscv64-dev`: nothing is written while the
        # record still develops on another branch, while `riscv64-dev` is
        # missing, or while `riscv64` heads an open pull request of the
        # fork, whose head a rewrite would change.
        try:
            blocked = upstream_branch_blocked(read_api, record)
            if blocked:
                raise HandoffBlocked(blocked)
            # The head `riscv64` resolves to now is the lease; nothing is
            # written while an upstream PR is open from it.
            observed = collect.branch_head(read_api, fork, UPSTREAM_REF)
            observed = observed and observed["head"]
            # A branch that already holds the reviewed series signed is
            # recorded as it is; anything else is replaced under the lease.
            clean = observed if observed and signed_image(work, plan, observed) else None
            open_prs = [] if clean else \
                collect.upstream_pull_requests(read_api, record, UPSTREAM_REF)
        except collect.CollectError as error:
            raise HandoffError(f"the upstream branch cannot be read: "
                               f"{isolation.clean_text(error, 200)}") from None
        if clean is None:
            if open_prs:
                raise HandoffBlocked(f"an upstream PR is open from {UPSTREAM_REF}: "
                                     + ", ".join(f"#{p.get('number')}" for p in open_prs[:5]))
            from pipeline import publisher
            token = fork_token()
            # Each commit of the reviewed series is created again through
            # the Git Data API of the fork, which GitHub signs: the signed
            # head has the reviewed trees and messages, not its SHA.
            try:
                clean = fork_push.sign_series(work, fork_push.GitData(fork, token),
                                              start=plan["base_sha"], head=built["head"])
            except fork_push.PushRejected as error:
                raise HandoffInvalid(f"the reviewed series cannot be signed: {error}") from None
            except (fork_push.PushInfraError, subprocess.CalledProcessError) as error:
                raise HandoffError(f"the reviewed series could not be signed: "
                                   f"{isolation.clean_text(error, 200)}") from None
            args = publisher.lease_refspec(clean, observed, UPSTREAM_REF)
            runner = push or (lambda w, a, auth: _git(w, "push", "--porcelain",
                                                      fork_push._url(fork), *a, check=False,
                                                      env=auth))
            collect.write("PUSH", f"{fork} {' '.join(args)}")
            pushed = runner(work, args, fork_push._auth_env(token))
            if pushed.returncode:
                err = pushed.stderr.decode()[-300:] + (pushed.stdout.decode()
                                                       if isinstance(pushed.stdout, bytes) else "")
                if "stale info" in err or "fetch first" in err or "non-fast-forward" in err \
                        or "already exists" in err:
                    raise HandoffInvalid(f"the lease on {UPSTREAM_REF} conflicts: {err[-200:]}")
                raise HandoffError(f"the lease write failed: {err[-200:]}")
        try:
            after = collect.branch_head(read_api, fork, UPSTREAM_REF)
        except collect.CollectError as error:
            raise HandoffError(f"the ref readback failed: "
                               f"{isolation.clean_text(error, 200)}") from None
        if not after or after["head"] != clean:
            raise HandoffError("the ref readback does not show the signed reviewed head")
        ci = {"ci_dispatch": NOT_NEEDED}
        added = debug_workflows_only(work, clean=clean, candidate=plan["approved"]) \
            if review.get("clean_tree") != review.get("candidate_tree") else []
        if added:
            # The debug commits only add or change workflows: every other
            # file of the clean head is the candidate head's, so the code
            # under test is the code the candidate head's CI tested, and its
            # CI is CI on the clean head (`ci_head`). A job a debug commit
            # removes from a workflow was taken off the fork's CI on purpose.
            ci = {"ci_dispatch": NOT_NEEDED, "ci_reason": isolation.clean_text(
                "the clean head has the tree of the candidate head without the workflow "
                "changes of its debug commits: " + ", ".join(added[:5]), 300)}
        elif review.get("clean_tree") != review.get("candidate_tree"):
            # The clean head has another tree than the candidate head: CI must
            # run on it, and `riscv64` has no pull request to trigger it.
            send = dispatch or _dispatch
            ci = dispatch_clean_head_ci(
                read_api, fork=fork, head=clean,
                workflow_path=candidate_workflow(record, evidence),
                dispatch=lambda path, body: send(fork_token(), path, body), wait=wait)
        return {"clean_head": clean, "series_head": built["head"], "replaced": observed,
                "written": observed != clean, **ci}
    finally:
        if tmp:
            tmp.cleanup()


def _dispatch(token: str, path: str, body: dict) -> Any:
    """POST one workflow dispatch on the fork with the fork token."""
    import urllib.request

    if not re.fullmatch(r"/repos/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/actions/workflows/"
                        r"[A-Za-z0-9_.-]+\.ya?ml/dispatches", path):
        raise HandoffError("unsupported dispatch path")
    collect.write("POST", path, body)
    request = urllib.request.Request(
        "https://api.github.com" + path, data=json.dumps(body).encode(), method="POST",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                 "Content-Type": "application/json", "X-GitHub-Api-Version": "2022-11-28"})
    with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
        return response.status


# What the build of `riscv64` did for CI on its clean head
# (``clean_head_ci_dispatch`` of the record): nothing was
# needed (the clean head has the candidate's tree), the project's required
# workflow was dispatched on `riscv64` and its run read back by head, a run of
# it already exists for the head, or the workflow cannot be dispatched.
NOT_NEEDED, DISPATCHED, EXISTS, UNSUPPORTED = "not_needed", "dispatched", "exists", "unsupported"
_WORKFLOW_PATH = re.compile(r"^\.github/workflows/[A-Za-z0-9_.-]+\.ya?ml$")
MAX_WORKFLOW_BYTES = 512 * 1024


def candidate_workflow(record: dict, evidence: dict) -> str | None:
    """The workflow of the required CI run on the candidate head, from its
    committed evidence."""
    ci = evidence.get(record.get("last_ci_evidence_id") or "") or {}
    path = str((ci.get("ci") or {}).get("workflow_path") or "")
    return path if _WORKFLOW_PATH.match(path) else None


def workflow_dispatchable(text: str) -> bool:
    """Whether a workflow file, read as data, can be dispatched with no
    input: its triggers include ``workflow_dispatch`` and every input it
    declares has a default or is optional. Nothing in it is run."""
    import yaml

    if len(text.encode()) > MAX_WORKFLOW_BYTES:
        return False
    try:
        workflow = yaml.safe_load(text)
    except yaml.YAMLError:
        return False
    if not isinstance(workflow, dict):
        return False
    on = workflow.get("on", workflow.get(True))
    if on == "workflow_dispatch":
        return True
    if isinstance(on, list):
        return "workflow_dispatch" in on
    if not isinstance(on, dict) or "workflow_dispatch" not in on:
        return False
    inputs = ((on.get("workflow_dispatch") or {}).get("inputs") or {}) \
        if isinstance(on.get("workflow_dispatch") or {}, dict) else {}
    return isinstance(inputs, dict) and all(
        not (isinstance(i, dict) and i.get("required") and i.get("default") is None)
        for i in inputs.values())


def dispatch_refusal(text: str) -> str | None:
    """Why the pipeline does not dispatch a workflow file, read as data, on
    the fork, or ``None``: a job that writes and that a dispatch with no
    inputs would run (``provisioning.dispatch_problem``: only a release or a
    tag gates it, a bare test of a boolean input that defaults to false,
    since the dispatch passes none, and a test of a named branch other than
    `riscv64` or of another owner, since it dispatches on `riscv64` in the
    fork). `workflow_dispatch` gates the writing
    jobs of a workflow the pipeline enables because this dispatch is the
    pipeline's only one, and it refuses them."""
    import yaml

    from pipeline import provisioning

    try:
        workflow = yaml.safe_load(text)
    except yaml.YAMLError:
        return "the workflow is not valid YAML"
    if not isinstance(workflow, dict):
        return "the workflow is not a mapping"
    return provisioning.dispatch_problem(workflow, text)


def ci_dispatch_record(record: dict, result: dict) -> dict:
    """``clean_head_ci_dispatch`` of the record, from what the build of the
    upstream branch did for CI on its clean head."""
    status = result.get("ci_dispatch")
    reason = result.get("ci_reason") or {
        NOT_NEEDED: "the clean head has the tree of the candidate head",
        DISPATCHED: "the required workflow was dispatched on the upstream branch",
        EXISTS: "a run of the required workflow already exists for the head",
        UNSUPPORTED: "the required workflow cannot be dispatched",
    }.get(status, str(status))
    run = result.get("ci_run_id")
    return {"head_sha": result["clean_head"], "dispatched": status == DISPATCHED,
            "reason": isolation.clean_text(f"{status}: {reason}", 300),
            "workflow": result.get("ci_workflow") or None,
            "run_id": int(run) if run else None}


def _dispatch_status(record: dict) -> str | None:
    recorded = record.get("clean_head_ci_dispatch") or {}
    if recorded.get("head_sha") != record.get("clean_head_sha"):
        return None
    return str(recorded.get("reason") or "").partition(":")[0] or None


def ci_dispatch_reason(record: dict) -> str | None:
    """Why the build of the upstream branch did not dispatch CI on the clean
    head, as it recorded it, or ``None``."""
    recorded = record.get("clean_head_ci_dispatch") or {}
    if _dispatch_status(record) != UNSUPPORTED:
        return None
    reason = str(recorded.get("reason") or "").partition(": ")[2]
    return reason or None


def _runs_for(read_api: collect.Api, fork: str, workflow: str, head: str) -> list[dict]:
    query = urllib.parse.urlencode({"branch": UPSTREAM_REF, "head_sha": head, "per_page": 20})
    data = read_api.get(f"/repos/{fork}/actions/workflows/{workflow}/runs?{query}") or {}
    return [r for r in data.get("workflow_runs") or [] if isinstance(r, dict)
            and r.get("head_sha") == head]


def dispatch_clean_head_ci(read_api: collect.Api, *, fork: str, head: str,
                           workflow_path: str | None, dispatch: Callable[[str, dict], Any] | None,
                           wait: Callable[[float], None] | None = None,
                           readbacks: int = 3) -> dict:
    """Run the project's required CI workflow on the clean head of `riscv64`.

    The workflow of the required CI run on the candidate head is read at the
    clean head, as data. When it can be dispatched (``workflow_dispatch``
    with no required input), it is dispatched on ``refs/heads/riscv64`` with
    the fork token unless a run of it already
    exists for the head, and the run is read back by its head SHA. A
    workflow that cannot be dispatched is reported as such: the CI wait then
    waits for a human (``require_clean_head_ci``). A failed dispatch or a run
    that is not read back is a failed call: the next pass finds the run by
    its head and dispatches nothing again."""
    import base64
    import time

    if not workflow_path:
        return {"ci_dispatch": UNSUPPORTED, "ci_workflow": ""}
    name = workflow_path.rsplit("/", 1)[1]
    try:
        content = read_api.get(f"/repos/{fork}/contents/{urllib.parse.quote(workflow_path)}"
                               f"?ref={head}") or {}
        text = base64.b64decode(content.get("content") or "").decode("utf-8")
    except (collect.CollectError, ValueError, UnicodeDecodeError):
        return {"ci_dispatch": UNSUPPORTED, "ci_workflow": workflow_path}
    if not workflow_dispatchable(text):
        return {"ci_dispatch": UNSUPPORTED, "ci_workflow": workflow_path}
    why = dispatch_refusal(text)
    if why:
        # A writing job the dispatch would reach: never dispatched, so a
        # human runs CI on the clean head (``require_clean_head_ci``).
        return {"ci_dispatch": UNSUPPORTED, "ci_workflow": workflow_path,
                "ci_reason": isolation.clean_text(f"{workflow_path} is not dispatched: {why}", 300)}
    runs = _runs_for(read_api, fork, name, head)
    if runs:
        return {"ci_dispatch": EXISTS, "ci_workflow": workflow_path,
                "ci_run_id": int(max(r.get("id") or 0 for r in runs))}
    if dispatch is None:
        raise HandoffError("dispatching CI on the clean head needs the CI token")
    try:
        dispatch(f"/repos/{fork}/actions/workflows/{name}/dispatches",
                 {"ref": f"refs/heads/{UPSTREAM_REF}"})
    except collect.DryRun:
        raise
    except Exception as error:  # every failure of the write is a failed call
        raise HandoffError(f"the CI dispatch failed: {isolation.clean_text(error, 200)}") from None
    for attempt in range(readbacks):
        (wait or time.sleep)(5 * (attempt + 1))
        runs = _runs_for(read_api, fork, name, head)
        if runs:
            return {"ci_dispatch": DISPATCHED, "ci_workflow": workflow_path,
                    "ci_run_id": int(max(r.get("id") or 0 for r in runs))}
    raise HandoffError(f"no run of {workflow_path} is read back for the clean head")


def debug_workflows_only(work: Path, *, clean: str, candidate: str) -> list[str]:
    """The workflow files the candidate head adds to or changes from the
    clean head, when they are the only difference between their trees, or
    ``[]``: a debug commit that only adds a workflow to run the series on the
    fork, or changes one to fit the fork (a trigger, a retired runner, a job
    that needs a secret the fork lacks), leaves the code under test
    unchanged."""
    out = _git(work, "diff", "--no-renames", "--name-status", "-z", clean, candidate,
               check=False)
    if out.returncode:
        return []
    fields = out.stdout.decode("utf-8", "replace").split("\0")
    pairs = [(fields[i], fields[i + 1]) for i in range(0, len(fields) - 1, 2)]
    if not pairs or any(status not in ("A", "M") or not _WORKFLOW_PATH.match(path)
                        for status, path in pairs):
        return []
    return sorted(path for _status, path in pairs)


def clean_head_ci_missing(record: dict, now: str, *, has_runs: bool) -> bool:
    """Whether CI on the clean head waited long enough (``require_clean_head_ci``):
    no run exists and the build reported that the workflow cannot be
    dispatched, or the bounded wait since the clean head was confirmed (or
    since the last resume) has passed."""
    from datetime import datetime, timedelta

    since = record.get("clean_head_ci_since") or record.get("updated_at")
    if datetime.fromisoformat(now) - datetime.fromisoformat(since) \
            >= timedelta(hours=lifecycle.CLEAN_HEAD_CI_WAIT_HOURS):
        return True
    return _dispatch_status(record) == UNSUPPORTED and not has_runs


def ci_head(record: dict, review: dict) -> str:
    """The head whose CI is CI on the clean head: the clean head, or the
    approved candidate head when the reviewed series has its tree (the
    approved series had no debug commit), since CI is a function of the
    tree, or when the build of `riscv64` recorded that the trees differ only
    by workflows the debug commits add or change (``debug_workflows_only``)."""
    data = (review or {}).get("data") or {}
    if data.get("clean_tree") and data.get("clean_tree") == data.get("candidate_tree"):
        return data["approved_head"]
    if data.get("approved_head") and _dispatch_status(record) == NOT_NEEDED:
        # The build of `riscv64` found that the clean head has the tree of
        # the candidate head without the workflow changes of its debug commits.
        return data["approved_head"]
    return record["clean_head_sha"]


def signed_series_problem(commits: list[dict], review: dict) -> str | None:
    """Why the commits of the clean series, as the compare API lists them,
    are not the reviewed series signed, or ``None``: one commit for each
    reviewed commit, in order, each with its tree and message (trailing
    newlines aside) and a signature GitHub verifies. The reviewed head
    itself, unsigned, is not."""
    reviewed = review.get("commits") or []
    if len(commits) != len(reviewed):
        return f"it has {len(commits)} commits, the reviewed series {len(reviewed)}"
    for commit, own in zip(commits, reviewed):
        data = commit.get("commit") or {}
        sha = str(commit.get("sha"))[:12]
        if (data.get("tree") or {}).get("sha") != own.get("tree"):
            return f"commit {sha} does not have the reviewed tree"
        if str(data.get("message") or "").rstrip("\n") != str(own.get("message") or "").rstrip("\n"):
            return f"commit {sha} does not have the reviewed message"
        if not (data.get("verification") or {}).get("verified"):
            return f"commit {sha} is not signed"
    return None


def package_inputs(evidence: dict, record: dict, read_api: collect.Api) -> dict:
    """The verified plan, the accepted submission rewrite, the CI evidence
    of the clean head, and the exact clean series of `riscv64`, read from
    committed state (``evidence``, by id) and the fork."""
    def named(eid: str | None) -> dict:
        value = evidence.get(eid or "")
        if not value:
            raise HandoffError("the record names no evidence")
        return value

    plan, ci = named(record.get("plan_evidence_id")), named(record.get("last_ci_evidence_id"))
    review = named(record.get("submission_rewrite_id"))
    try:
        accepted_rewrite(record, {review["evidence_id"]: review})
    except lifecycle.TransitionError as error:
        raise HandoffError(str(error)) from None
    head = record["clean_head_sha"]
    if (ci.get("ci") or {}).get("head_sha") != ci_head(record, review):
        raise HandoffError("the CI evidence is not for the clean head")
    cmp = collect.compare_commits(read_api, record["fork"]["name"], record["upstream"]["base_sha"], head)
    if cmp.get("behind_by") != 0 or int(cmp.get("total_commits") or 0) > MAX_COMMITS:
        raise HandoffError("the clean series cannot be read in full")
    problem = signed_series_problem(cmp.get("commits") or [], review["data"])
    if problem:
        raise HandoffError(f"the clean head is not the reviewed series signed: {problem}")
    commits = [{"sha": c["sha"], "message": (c.get("commit") or {}).get("message") or ""}
               for c in cmp.get("commits") or []]
    files = [f["filename"] for f in cmp.get("files") or []]
    return {"plan": plan, "ci": ci, "review": review, "commits": commits, "files": files}


def is_package_of(body: str, record: dict, package: dict) -> bool:
    """Whether a comment found by its marker is a package of the record's
    current approval: the exact bytes of this package, or a package posted
    earlier for the same approval, which ends with the marker and names the
    approval's command. A marker anywhere else (quoted, or in
    another comment) is not a package."""
    if hashlib.sha256(body.encode()).hexdigest() == package["digest"]:
        return True
    lines = body.split("\n")
    approval = _code(record["handoff_approval"]["command_id"], 120)
    # A package posted before the plan rename names its plan the `dossier`,
    # and one posted by a package operation names that operation.
    named = re.compile(rf"- (?:Package operation: `op-[0-9a-f]{{24}}`; approval|Approval): "
                       rf"{re.escape(approval)}; "
                       r"(?:plan|dossier) evidence: `[^`\n]*`; (?:review|rewrite) evidence: `[^`\n]*`")
    return lines[-1] == package["marker"] and any(named.fullmatch(line) for line in lines)


def post_package(record: dict, evidence: dict, *, read_api: collect.Api, issue_api) -> dict:
    """Post, or discover by its marker, the one App-authored package
    comment, and read it back. ``issue_api`` is a ``status_ledger.Api`` with
    the control App token of the controller job. Raises ``HandoffMoved`` when `riscv64`
    does not resolve to the clean head (nothing is posted) and
    ``HandoffError`` for a failed or unclear call."""
    from pipeline import status_ledger

    try:
        package = build_package(record, **package_inputs(evidence, record, read_api))
    except collect.CollectError as error:
        raise HandoffError(f"the clean series cannot be read: "
                           f"{isolation.clean_text(error, 200)}") from None
    number = record["tracking_issue"]["number"]
    marker = package["marker"]
    try:
        comments = status_ledger.issue_comments(issue_api, number)
        # Only an App-authored package of this approval is discovered; a
        # comment of anyone else, or one that only carries the marker, is
        # not the package.
        existing = [c for c in comments if (c.get("user") or {}).get("login") == APP_LOGIN
                    and marker in (c.get("body") or "")
                    and is_package_of(c.get("body") or "", record, package)]
        if existing:
            comment = existing[0]
        else:
            # The check before the effect: the package is posted only while
            # the branch still resolves to the clean head it names. A
            # moved, deleted, or renamed branch returns to development
            # (`return_for_repair`); a failed read is a failed call.
            observed = upstream_branch_at(read_api, record)
            if observed != record["clean_head_sha"]:
                raise HandoffMoved(f"the branch {UPSTREAM_REF} resolves to {observed}, not the "
                                   "clean head; the package is not posted")
            comment = issue_api.request("POST",
                                        f"/repos/{CONTROL_REPO}/issues/{number}/comments",
                                        {"body": package["comment"]})
        observed = issue_api.request("GET",
                                     f"/repos/{CONTROL_REPO}/issues/comments/{comment['id']}")
    except (HandoffError, collect.DryRun):
        raise
    except Exception as error:  # every failure of a call is a failed call
        raise HandoffError(f"the package comment could not be posted or read: "
                           f"{isolation.clean_text(error, 200)}") from None
    body = observed.get("body") or ""
    if (observed.get("user") or {}).get("login") != APP_LOGIN or marker not in body \
            or (not existing and body != package["comment"]):
        raise HandoffError("the package comment readback does not match")
    return {"comment_id": int(observed["id"]),
            "comment_url": str(observed.get("html_url") or ""),
            "body_sha256": hashlib.sha256(body.encode()).hexdigest(), "marker": marker,
            "existing": bool(existing)}
