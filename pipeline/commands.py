# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Parser for the explicit ``/upstreaming`` command grammar (plan section 7.3).

Only the first nonblank line of a comment is considered. It must be a single
unquoted, non-fenced command. Anything else (quoted examples, fenced blocks,
multiple commands, unknown verbs or fields, malformed values) is rejected.
The parser never interprets commands embedded in other text.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

COMMAND_VERSION = 1
PREFIX = "/upstreaming"

_SHA = r"[0-9a-f]{40}"
_ID = r"[A-Za-z0-9][A-Za-z0-9._/-]{0,127}"
_INT = r"[0-9]{1,9}"
_REASON = r".{1,2000}"
# A reason is stored as state text, where each U+2014 becomes two hyphens
# (`state.normalize_state_text`): the stored reason must still fit the 2000
# characters of the schemas, so the bound is checked on the stored length.
REASON_LIMIT = 2000
_CLASS = r"configuration_integration|architecture_correctness|optimized_backend"
_PATHS = r"[A-Za-z0-9_.*/?\[\]{},-]{1,500}"
# The history operations of a scope grant on resume.
_OPERATIONS = r"(?:append|rewrite)(?:,(?:append|rewrite))?"
# A Git branch name; ``intake.canonical_branch`` checks the rest of the rules.
_BRANCH = r"[A-Za-z0-9][A-Za-z0-9._/-]{0,254}"
# A pull request: its number, or its URL on GitHub. ``tracked_pull`` reads it.
_PULL_URL = r"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/([0-9]{1,9})/?"
_PR = rf"#?[0-9]{{1,9}}|{_PULL_URL.replace('(', '(?:')}"

# verb -> {field: regex}; every listed field is required unless it is in
# OPTIONAL for that verb; no other fields are allowed.
#
# ``reason`` is always optional: a command that gives none is accepted, and
# what it records carries no reason of the human.
#
# ``contribution`` is always optional: a command is posted on the
# contribution's own tracking issue, and the controller resolves it from that
# issue. If given, it must match the issue's contribution.
#
# ``revision`` is required for commands that change or approve work (so an
# approval cannot apply to work that moved since you read it) and optional
# for stop commands (stopping is always safe, a stale stop is honored).
GRAMMAR: dict[str, dict[str, str]] = {
    # The commands of the lifecycle table.
    "pause": {"contribution": _ID, "revision": _INT, "reason": _REASON},
    # A resume that requests a write task may also grant its scope: ``paths``
    # (exact paths the task may change beyond the admitted scope; a glob is
    # refused by the controller, with the reason) and
    # ``operations`` (the history operations it may use, ``rewrite`` included).
    # The grant is recorded as ``scope_grant`` (``controller.scope_grant``).
    "resume": {"contribution": _ID, "revision": _INT, "reason": _REASON,
               "paths": _PATHS, "operations": _OPERATIONS},
    "park": {"contribution": _ID, "revision": _INT, "reason": _REASON},
    # Re-run planning on an existing development PR. In
    # `handoff.waiting_upstream_pr` it names the exact clean head. In
    # `parked.idle` a refresh starts a new generation; ``class`` and ``paths``
    # are then recorded as the admission override, and ``branch`` names the
    # upstream target branch of the new generation.
    "refresh": {"contribution": _ID, "revision": _INT, "reason": _REASON, "head": _SHA,
                "class": _CLASS, "paths": _PATHS, "branch": _BRANCH},
    # Only from `parked.idle`; the contribution is then closed.
    "abandon": {"contribution": _ID, "revision": _INT, "reason": _REASON},
    # The one submission command: it names the exact revision and the exact
    # candidate head of `handoff.awaiting_submission`.
    "submit-upstream": {"contribution": _ID, "revision": _INT, "head": _SHA},
    # Withdraws the submission package of `handoff.waiting_upstream_pr`; it
    # names the exact revision and the exact clean head.
    "retract-pr": {"contribution": _ID, "revision": _INT, "head": _SHA},
    # Names, in upstream review, the upstream pull request the contribution
    # follows in place of the recorded one: ``pr`` is its number in the
    # upstream repository, or its URL. One from the upstream branch of the
    # contribution fork is worked on; any other is tracked and never written.
    "track": {"contribution": _ID, "revision": _INT, "pr": _PR, "reason": _REASON},
    # The intake command, outside the lifecycle table.
    "authorize-followup": {"contribution": _ID, "revision": _INT, "proposal": _ID},
}

# Commands outside the lifecycle table: they act on intake.
INTAKE_COMMANDS = frozenset({"authorize-followup"})

SUBMIT_FORM = "/upstreaming submit-upstream revision=N head=FULL_SHA"
RESUME_FORM = '/upstreaming resume revision=N [reason="..."]'
GRANT_FORM = ('/upstreaming resume revision=N paths=pyproject.toml,.github/workflows/CI.yml '
              'operations=rewrite reason="..."')
OVERRIDE_FORM = ('/upstreaming refresh revision=N class=configuration_integration '
                 'paths=".github/workflows/*" reason="..."')
REFRESH_FORM = '/upstreaming refresh revision=N [reason="..."]'
BRANCH_FORM = '/upstreaming refresh revision=N branch=NAME [reason="..."]'
TRACK_FORM = '/upstreaming track pr=NUMBER_OR_URL [reason="..."]'

# The reply to a resume in `parked.idle` that has no pause to end: a new
# generation starts with a refresh there.
PARKED_RESUME = ("`/upstreaming resume` does not apply in `parked.idle`. To start again, post "
                 f"`{REFRESH_FORM}`. Add `class=` and `paths=` for an admission override, or "
                 f"`branch=` for another upstream target branch: `{BRANCH_FORM}`")
# The reply to a resume of a contribution that has ended (`closed.idle`,
# `released.idle`) and is not paused: there is nothing to resume.
ENDED_RESUME = "`/upstreaming resume` does not apply: the contribution has ended for good"
# Fields that moved from one command to another, with the reply that names
# where they are given now.
MOVED_FIELDS: dict[tuple[str, str], str] = {
    ("resume", "class"): (f"`class` is given on `/upstreaming refresh` in `parked.idle`: "
                          f"`{OVERRIDE_FORM}`"),
}

# Commands the lifecycle no longer has, with what replaced them. They are
# rejected with this message instead of being reported as unknown.
RETIRED: dict[str, str] = {
    verb: f"`{verb}` is retired. Post `{SUBMIT_FORM}` once CI passed, in `handoff.awaiting_submission`"
    for verb in ("request-handoff", "approve-handoff", "register-upstream-pr")
}
RETIRED["block"] = (
    "`block` is retired. Post `/upstreaming pause revision=N [reason=\"...\"]` to stop, and "
    "`/upstreaming resume revision=N [reason=\"...\"]` to continue")
RETIRED["approve-scope"] = (
    "`approve-scope` is retired. The fork is set up before planning, and the plan decides. To restart "
    f"a parked contribution, post `{REFRESH_FORM}`, or `{BRANCH_FORM}` for another target branch")
RETIRED["provision"] = (
    "`provision` is retired. The fork is set up by itself. If it waits for you, fix the cause "
    f"and post `{RESUME_FORM}`")
RETIRED["restart"] = (
    f"`restart` is retired. In `parked.idle`, post `{REFRESH_FORM}`, or `{BRANCH_FORM}` for "
    "another upstream target branch")
RETIRED["clarify"] = f"`clarify` is retired. Once the cause is fixed, post `{RESUME_FORM}`"
RETIRED["revise-scope"] = (
    f"`revise-scope` is retired. Post `{REFRESH_FORM}` for a new plan. In `parked.idle`, "
    f"`{OVERRIDE_FORM}` adds an admission override")

RETIRED["force-develop"] = (
    f"`force-develop` is retired. In `parked.idle`, post `{OVERRIDE_FORM}`")

# Commands that stop work; processed before everything else in a tick.
URGENT = frozenset({"pause", "park", "abandon"})

OPTIONAL: dict[str, frozenset[str]] = {
    verb: frozenset({"contribution", "reason"} | ({"revision"} if verb in URGENT else set()))
    for verb in GRAMMAR
}
OPTIONAL["refresh"] = OPTIONAL["refresh"] | {"head", "class", "paths", "branch"}
OPTIONAL["resume"] = OPTIONAL["resume"] | {"paths", "operations"}
# Tracking a pull request reads nothing of the work in progress, so a stale
# revision, or none, is honored like a stop.
OPTIONAL["track"] = OPTIONAL["track"] | {"revision"}

_TOKEN_RE = re.compile(r'\s*([a-z][a-z-]*)=("((?:[^"\\]|\\.)*)"|[^\s"]+)')
# Phones and some editors replace a typed straight quote by a typographic one
# (U+201C, U+201D). A command line the strict form refuses is read once more
# with either kind as a delimiter of a quoted value; such a value holds no
# double quote of any kind, so a typographic quote never ends a value that
# straight quotes delimit correctly.
_QUOTES = '"\u201c\u201d'
_LENIENT_TOKEN_RE = re.compile(
    rf'\s*([a-z][a-z-]*)=([{_QUOTES}]((?:[^{_QUOTES}\\]|\\.)*)[{_QUOTES}]|[^\s{_QUOTES}]+)')


class CommandError(ValueError):
    pass


@dataclass(frozen=True)
class Command:
    verb: str
    args: dict[str, str] = field(default_factory=dict)
    version: int = COMMAND_VERSION

    @property
    def contribution(self) -> str | None:
        return self.args.get("contribution")

    @property
    def revision(self) -> int | None:
        r = self.args.get("revision")
        return int(r) if r is not None else None


def tracked_pull(command: Command) -> tuple[str | None, int]:
    """The pull request a ``track`` command names: the repository its URL
    names (``None`` for a bare number, which is a pull request of the
    upstream repository of the contribution) and its number."""
    value = command.args["pr"]
    url = re.fullmatch(_PULL_URL, value)
    if url:
        return url.group(1), int(url.group(2))
    return None, int(value.lstrip("#"))


def looks_like_command(body: str) -> bool:
    """Cheap pre-filter used before entering the serialized controller."""
    first = _first_nonblank(body)
    return first is not None and first.startswith(PREFIX + " ")


def _first_nonblank(body: str) -> str | None:
    for line in body.splitlines():
        if line.strip():
            return line
    return None


def parse(body: str) -> Command:
    """Parse a comment body into a Command or raise CommandError."""
    if not isinstance(body, str):
        raise CommandError("comment body is not text")
    if len(body.encode("utf-8")) > 16384:
        raise CommandError("comment too large")
    first = _first_nonblank(body)
    if first is None:
        raise CommandError("empty comment")
    if first != first.lstrip():
        # Indented lines render as code blocks in Markdown.
        raise CommandError("command must not be indented")
    if first.startswith((">", "```", "~~~")):
        raise CommandError("quoted or fenced text is not a command")
    if not first.startswith(PREFIX + " "):
        raise CommandError("first nonblank line is not an /upstreaming command")
    rest_lines = body.splitlines()
    idx = rest_lines.index(first)
    for line in rest_lines[idx + 1:]:
        if line.lstrip().startswith(PREFIX):
            raise CommandError("multiple commands in one comment")

    text = first[len(PREFIX):].strip()
    verb, _, tail = text.partition(" ")
    if verb in RETIRED:
        raise CommandError(RETIRED[verb])
    if verb not in GRAMMAR:
        raise CommandError(f"unknown command {verb!r}")
    tail = tail.rstrip()
    try:
        args = _arguments(verb, tail, _TOKEN_RE)
    except CommandError as strict:
        if not any(quote in tail for quote in _QUOTES[1:]):
            raise
        try:
            args = _arguments(verb, tail, _LENIENT_TOKEN_RE)
        except CommandError:
            raise strict from None
    return Command(verb=verb, args=args)


def _arguments(verb: str, tail: str, token: re.Pattern[str]) -> dict[str, str]:
    """The fields of the command ``verb`` read from ``tail`` with the token
    form ``token``, checked against the grammar."""
    spec = GRAMMAR[verb]
    args: dict[str, str] = {}
    pos = 0
    while pos < len(tail):
        m = token.match(tail, pos)
        if not m:
            raise CommandError(f"malformed arguments near {tail[pos:pos + 20]!r}")
        key = m.group(1)
        value = m.group(3) if m.group(3) is not None else m.group(2)
        if m.group(3) is not None:
            value = re.sub(r"\\(.)", r"\1", value)
        if key in args:
            raise CommandError(f"duplicate field {key!r}")
        if key == "version":
            if value != str(COMMAND_VERSION):
                raise CommandError(f"unsupported command version {value!r}")
        elif (verb, key) in MOVED_FIELDS:
            raise CommandError(MOVED_FIELDS[(verb, key)])
        elif key not in spec:
            raise CommandError(f"unknown field {key!r} for {verb}")
        else:
            if not re.fullmatch(spec[key], value, flags=re.DOTALL):
                raise CommandError(f"invalid value for {key!r}")
            if spec[key] == _REASON and len(value) + value.count("\u2014") > REASON_LIMIT:
                raise CommandError(f"{key!r} is longer than {REASON_LIMIT} characters once "
                                   "each long dash is stored as two hyphens")
            args[key] = value
        pos = m.end()
    missing = set(spec) - set(args) - OPTIONAL.get(verb, frozenset())
    if missing:
        raise CommandError(f"missing fields: {', '.join(sorted(missing))}")
    return args


def cmd_parse(args: argparse.Namespace) -> int:
    body = sys.stdin.read() if args.file == "-" else Path(args.file).read_text(encoding="utf-8")
    try:
        command = parse(body)
    except CommandError as error:
        print(json.dumps({"ok": False, "error": str(error)}))
        return 1
    print(json.dumps({"ok": True, "verb": command.verb, "args": command.args}))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m pipeline.commands")
    subcommands = parser.add_subparsers(dest="command", required=True)
    parse_command = subcommands.add_parser("parse")
    parse_command.add_argument("file")
    parse_command.set_defaults(handler=cmd_parse)
    args = parser.parse_args(argv)
    return args.handler(args)


if __name__ == "__main__":
    raise SystemExit(main())
