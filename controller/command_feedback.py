# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Append actionable App-authored replies for rejected issue commands."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

import commands
import engine
from comment_links import link, link_references
from common import CONTROL_REPO
from status_ledger import Api, LedgerError, issue_comments, issue_gone

TEMPLATES = {
    "refresh-override": commands.OVERRIDE_FORM,
    "submit-upstream": "/upstreaming submit-upstream revision=N head=FULL_SHA",
    "retract-pr": "/upstreaming retract-pr revision=N head=FULL_SHA",
    "pause": '/upstreaming pause revision=N [reason="..."]',
    "park": '/upstreaming park revision=N [reason="..."]',
    "abandon": '/upstreaming abandon revision=N [reason="..."]',
    "refresh": '/upstreaming refresh revision=N [reason="..."]',
    "resume": '/upstreaming resume revision=N [reason="..."]',
}
# A retired command is answered with the form of the command that replaced it.
REPLACEMENTS = {
    "request-handoff": "submit-upstream",
    "approve-handoff": "submit-upstream",
    "register-upstream-pr": "submit-upstream",
    "block": "pause",
    "approve-scope": "refresh",
    "provision": "resume",
    "restart": "refresh",
    "clarify": "resume",
    "revise-scope": "refresh",
    "force-develop": "refresh-override",
}
# A rejection that moves the command to another form, by reason: a resume in
# `parked.idle` is answered with the refresh that starts a new generation.
MOVED = {
    commands.PARKED_RESUME: "refresh",
    **{reason: "refresh-override" for (verb, _name), reason in commands.MOVED_FIELDS.items()
       if verb == "resume"},
}
# A well-formed command no row of the current state takes (`engine.not_applicable`):
# posting it again changes nothing until the contribution reaches a state that
# takes it, so the reply never offers it again as the form to post.
# The longest command quoted back whole in a reply; a longer one is linked.
MAX_QUOTE = 8000
NOT_APPLICABLE = re.compile(r"`/upstreaming [a-z][a-z-]*` does not apply in `[a-z_.]+`")


def _verb(body: str, receipt: dict) -> str:
    if receipt.get("verb"):
        return receipt["verb"]
    match = re.match(r"\s*/upstreaming\s+([a-z][a-z-]*)", body)
    return match.group(1) if match else ""


def render(receipt: dict, original: dict) -> str:
    """The reply to a rejected command: what happened, what to do, the
    reason, and the command quoted in a collapsed block."""
    login = (receipt.get("actor") or {}).get("login") or (original.get("user") or {}).get("login")
    if not login or not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})", login):
        raise LedgerError("rejected command has no valid author login")
    body = (original.get("body") or "").strip()
    # The command is quoted whole; one too long to quote is linked instead.
    quoted = ("\n".join("> " + line for line in body.splitlines()) if len(body) <= MAX_QUOTE
              else f"Too long to quote here: see {link(original['html_url'], 'your comment')}."
              if original.get("html_url") else "Too long to quote here.")
    reason = (receipt.get("reason") or receipt.get("result") or "command rejected").strip()
    marker = f"<!-- upstreaming-command-feedback:{receipt['comment_id']} -->"
    # The reason, whole, on one line.
    short_reason = " ".join(reason.split())
    sent = f"<details>\n<summary>Your command</summary>\n\n{quoted}\n\n</details>"
    verb = _verb(body, receipt)

    def reply(what: str, action: str, form: str | None = None, why: bool = True) -> str:
        lines = [f"@{login}, {what}", "", f"**Your action:** {action}"]
        if form:
            lines += ["", f"```text\n{form}\n```"]
        if why:
            lines += ["", f"- Reason: {short_reason}"]
        # A `#N` here was written on the tracking issue, so it is in the
        # control repository; every reference is named in full.
        return link_references("\n".join(lines) + f"\n\n{sent}\n\n{marker}", CONTROL_REPO)

    if reason == "already paused":
        revision = receipt.get("revision")
        suffix = f" revision={revision}" if revision is not None else " revision=N"
        return reply("nothing changed: the contribution is already paused.",
                     "Nothing to do. To continue it, post:", f'/upstreaming resume{suffix} reason="..."',
                     why=False)
    if reason == "not paused" and verb == "resume":
        # An active contribution may still wait for a person (a submission, an
        # answer): the reply points to the status entry, which names that step.
        return reply("nothing changed: the contribution is already active.",
                     "Nothing to do for this command. The latest status entry on this issue says "
                     "what to do now.", why=False)
    if reason == commands.ENDED_RESUME:
        return reply("nothing changed: the contribution has ended, and no command resumes it.",
                     "Nothing to do.", why=False)
    if reason in engine.HELD_COMMANDS.values():
        return reply("nothing changed: the command is well-formed, and no other form of it is "
                     "accepted.", "Nothing to do.")
    if reason not in MOVED and NOT_APPLICABLE.match(reason):
        return reply("this command does not apply now, and nothing changed.",
                     "Do not post it again yet: it is accepted only in the states named in the "
                     "reason. The latest status entry on this issue says what to do now.")
    template = TEMPLATES.get(MOVED.get(reason) or REPLACEMENTS.get(verb, verb))
    if template:
        head = re.search(r"(?:^|\s)head=([0-9a-f]{40})(?:\s|$)", body)
        if head:
            template = template.replace("head=FULL_SHA", f"head={head.group(1)}")
        revision = receipt.get("revision")
        if revision is None:
            match = re.search(r"(?:^|\s)revision=(\d+)(?:\s|$)", body)
            revision = int(match.group(1)) if match else None
        if revision is not None:
            template = template.replace("revision=N", f"revision={revision}")
        return reply("this command was rejected, and nothing changed.",
                     "Post it again in this form:", template)
    return reply("this command was rejected, and nothing changed.",
                 "Check the reason, then post a new command.")


def publish(root: Path, token: str) -> list[dict]:
    api = Api(token)
    receipts = []
    cache: dict[int, list[dict] | None] = {}
    paths = sorted((root / ".state/commands").glob("*.json"))
    for path in paths[-512:]:
        receipt = json.loads(path.read_text())
        if receipt.get("result") != "rejected":
            continue
        issue = receipt["issue_number"]
        marker = f"<!-- upstreaming-command-feedback:{receipt['comment_id']} -->"
        if issue not in cache:
            try:
                cache[issue] = issue_comments(api, issue)
            except LedgerError as error:
                if not issue_gone(api, issue, error):
                    raise
                cache[issue] = None
        comments = cache[issue]
        if comments is None:
            receipts.append({"command_id": receipt["command_id"], "status": "issue_deleted"})
            continue
        existing = next((item for item in comments if marker in (item.get("body") or "")), None)
        original = api.request("GET", f"/repos/{CONTROL_REPO}/issues/comments/{receipt['comment_id']}")
        body = render(receipt, original)
        status = "created"
        if existing:
            if (existing.get("user") or {}).get("login") != "riseproject-dev[bot]":
                raise LedgerError("command feedback marker is not App-authored")
            if existing.get("body") == body:
                receipts.append({"command_id": receipt["command_id"], "comment_id": existing["id"], "status": "existing"})
                continue
            comment = api.request(
                "PATCH",
                f"/repos/{CONTROL_REPO}/issues/comments/{existing['id']}",
                {"body": body},
            )
            status = "updated"
        else:
            comment = api.request("POST", f"/repos/{CONTROL_REPO}/issues/{issue}/comments", {"body": body})
        observed = api.request("GET", f"/repos/{CONTROL_REPO}/issues/comments/{comment['id']}")
        if observed.get("body") != body or (observed.get("user") or {}).get("login") != "riseproject-dev[bot]":
            raise LedgerError("command feedback readback or App author mismatch")
        if not existing:
            comments.append(observed)
        receipts.append({"command_id": receipt["command_id"], "comment_id": observed["id"], "status": status})
    return receipts


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    result = publish(args.root, os.environ.get("GH_TOKEN", ""))
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, indent=2))
