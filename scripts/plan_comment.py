# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Publish an exact verified planning Result as a readable issue comment."""
from __future__ import annotations

import hashlib
import json
import os
import re
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from pipeline import collect
from pipeline.comment_links import link, link_references, linkify, quiet_mentions
from pipeline.common import CONTROL_REPO, canonical_json
from scripts.plan_gate import validate


class CommentError(ValueError):
    pass


def _text(value) -> str:
    """Recorded text, whole: the schema bounds it, and the comment never cuts
    it. Only an HTML comment opener is defused, so no text forges a marker."""
    return str(value).replace("\x00", "").replace("<!--", "&lt;!--").strip()


def _inline(value) -> str:
    """Recorded text as one line, for a name, a path, or a table cell."""
    return " ".join(_text(value).split())


def _block(value, indent: int = 2) -> str:
    """Recorded Markdown that follows a bullet label: its line breaks,
    paragraphs and lists are kept, indented so they stay in the bullet."""
    pad = " " * indent
    lines = [line.rstrip() for line in _text(value).splitlines()]
    return ("\n" + pad).join(lines).replace("\n" + pad + "\n", "\n\n")


def _names(values) -> str:
    """A list of short names, as one line."""
    values = values if isinstance(values, list) else []
    return ", ".join(_inline(v) for v in values) or "none"


def _coverage(entry) -> str:
    """One path coverage entry as `area: paths (assessment)`."""
    if not isinstance(entry, dict):
        return _block(entry, 4)
    paths = entry.get("paths") if isinstance(entry.get("paths"), list) else []
    shown = ", ".join(_code_span(p) for p in paths) or "none"
    return f"{_inline(entry.get('area', ''))}: {shown} ({_block(entry.get('assessment', ''), 4)})"


def marker(task: dict, result: dict) -> str:
    identity = {"contribution_id": task["contribution_id"], "revision": task["revision"],
                "run_id": str(result["run_id"]), "artifact_id": result["artifact_id"],
                "digest": result["digest"]}
    return "<!-- upstreaming-planning-result:" + hashlib.sha256(canonical_json(identity).encode()).hexdigest() + " -->"


def plan_marker(task: dict) -> str:
    """The stable marker of the one plan comment of a contribution."""
    return f"<!-- upstreaming-plan:{task['contribution_id']} -->"


def revision_marker(task: dict) -> str:
    return f"<!-- upstreaming-plan-revision:{int(task['revision'])} -->"


_REVISION = re.compile(r"<!-- upstreaming-plan-revision:(\d+) -->")


def shown_revision(body: str) -> int:
    """The revision a plan comment shows; a comment without the marker is -1."""
    found = _REVISION.search(body or "")
    return int(found.group(1)) if found else -1


_RESULT_MARKER = "<!-- upstreaming-planning-result:"
_UPDATE_LINE = re.compile(r"\A_Plan updated on \d{4}-\d{2}-\d{2} after a re-plan\._\n\n")
# One listing of the comments, paginated: at most this many pages of 100.
_MAX_PAGES = 10


def update_line(today: str) -> str:
    return f"_Plan updated on {today} after a re-plan._\n\n"


_SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9`(])")
_RISCV = re.compile(r"riscv|rv64|risc-v", re.IGNORECASE)
_OTHER_ARCH = re.compile(r"arm64|aarch64", re.IGNORECASE)
# The proposal entries a reader tracks; the others stay in the details.
_NEXT_STEPS = ("next_steps", "required_changes")
_RISCV64 = {"published": "riscv64 published", "absent": "no riscv64", "not_applicable": "n/a"}
# The bound of one comment. A plan over it loses whole folded sections, the
# largest first, each replaced by where the plan record holds it: no text is
# ever cut.
MAX_BODY = 60_000
# A list marker a model may put at the start of a line it was asked to
# write without one: `- `, `* `, `1. `, `(1) `.
_MARKER = re.compile(r"\A(?:[-*+]|\(?\d+[.)])\s+")


def _short_lines(value) -> list[str]:
    """The short lines a plan writes for the comment (its `highlights`, a
    `why`), each one whole line, or none."""
    if not isinstance(value, list):
        return []
    return [line for line in (_MARKER.sub("", _inline(v)) for v in value) if line]


def _bullets(value, count: int) -> list[str]:
    """The first whole sentences of a text, or the items of a list, as
    bullets. Only a plan from before the short fields is shown this way."""
    if isinstance(value, list):
        return [f"- {line}" for line in _short_lines(value)][:count]
    parts = []
    for part in _SENTENCE.split(_inline(value)):
        # A very short sentence ("Develop.") reads better with the next.
        if parts and len(parts[-1]) < 15:
            parts[-1] = f"{parts[-1]} {part}"
        else:
            parts.append(part)
    return [f"- {part}" for part in parts if part.strip()][:count]


def _first(value) -> str:
    """The first whole sentence of a text."""
    found = _bullets(value, 1)
    return found[0][2:] if found else ""


def _cell(value) -> str:
    return _inline(value).replace("|", "\\|")


def _code_span(value) -> str:
    return f"`{_inline(value).replace('`', '')}`"


def _fence(value, info: str = "") -> list[str]:
    """A fenced block whose fence no line of the text can close."""
    body = _text(value)
    ticks = "`" * max(3, max((len(m) for m in re.findall(r"`+", body)), default=0) + 1)
    return [f"{ticks}{info}", body, ticks]


def _is_other_arch(item: dict) -> bool:
    text = f"{item.get('decision', '')} {item.get('url', '')}"
    return bool(_OTHER_ARCH.search(text)) and not _RISCV.search(text)


def _details(summary: str, body: list[str]) -> list[str]:
    return ["<details>", f"<summary>{summary}</summary>", "", *body, "", "</details>", ""]


def _action(entry) -> str:
    """One workflow action as `name@version` with the pinned hash, if any."""
    name = _inline(entry.get("name", "")).replace("`", "")
    version = _inline(entry.get("version", "")).replace("`", "")
    sha = entry.get("sha") if re.fullmatch(r"[0-9a-f]{40}", str(entry.get("sha") or "")) else ""
    ref = f"{sha[:12]} ({version})" if sha and version else sha[:12] or version
    return f"`{name}@{ref}`" if ref else f"`{name}`"


def _stock(workflow: dict) -> str:
    """Whether a workflow is, or looks like, a stock generated one."""
    generator = _inline(workflow.get("generator", "")).replace("`", "")
    named = f" `{generator}`" if generator else ""
    return {"generated": f"is a stock generated workflow{named}",
            "looks_generated": f"looks like a stock generated workflow{named}",
            }.get(workflow.get("origin"), "is a hand-written workflow")


def _signals(workflow: dict) -> list[str]:
    """The CI signals a plan records for one workflow, each a short phrase."""
    found = []
    setup = workflow.get("toolchain_setup")
    if isinstance(setup, list) and setup:
        found.append("setup: " + ", ".join(_code_span(s) for s in setup))
    actions = workflow.get("actions")
    if isinstance(actions, list) and actions:
        found.append("actions: " + ", ".join(_action(a) for a in actions if isinstance(a, dict)))
    runners = workflow.get("runners")
    if isinstance(runners, list) and runners:
        found.append("runners: " + ", ".join(
            _code_span(r.get("label", "")) + (" (custom)" if r.get("custom") else "")
            for r in runners if isinstance(r, dict)))
    return found


def _ci(plan: dict) -> list[str]:
    """The CI section: only what the plan records. A stock generated
    workflow with a matrix change of one to four lines is one line."""
    ci = plan.get("ci")
    workflows = ci.get("workflows") if isinstance(ci, dict) else None
    if not isinstance(workflows, list) or not workflows:
        return []
    workflows = [w for w in workflows if isinstance(w, dict)]
    lines = ["### CI", ""]
    for workflow in workflows:
        path = _code_span(workflow.get("path", ""))
        changed = workflow.get("matrix_change_lines")
        simple = workflow.get("origin") in ("generated", "looks_generated") \
            and isinstance(changed, int) and 1 <= changed <= 4
        signals = _signals(workflow)
        if simple:
            tail = f" ({'; '.join(signals)})" if signals else ""
            lines.append(f"- {path} {_stock(workflow)}: riscv64 is a {changed}-line matrix change.{tail}")
            continue
        lines.append(f"- {path} {_stock(workflow)}.")
        lines += [f"  - {signal}" for signal in signals]
        if isinstance(changed, int):
            lines.append(f"  - matrix change: {changed} lines")
    for workflow in workflows:
        if not (workflow.get("matrix_excerpt") or workflow.get("proposed_change")):
            continue
        lines += ["", f"{_code_span(workflow.get('path', ''))}:"]
        if workflow.get("matrix_excerpt"):
            lines += ["", "Matrix now:", "", *_fence(workflow["matrix_excerpt"], "yaml")]
        if workflow.get("proposed_change"):
            lines += ["", "Proposed change:", "", *_fence(workflow["proposed_change"], "diff")]
    return lines + [""]


def _direction(plan: dict) -> list[str]:
    """The proposed direction a reader tracks: the decision, its scope, why,
    and the next steps. The rest of the proposal is in the details."""
    proposal = plan.get("proposal") or {}
    lines = ["### Proposed direction", "", f"- **Decision:** {_inline(proposal.get('decision'))}"]
    if proposal.get("admission_class"):
        lines.append(f"- **Class:** {_inline(proposal['admission_class'])}")
    paths = proposal.get("allowed_paths")
    if isinstance(paths, list) and paths:
        lines.append(f"- **Scope:** {len(paths)} path{'s' if len(paths) != 1 else ''}: "
                     + ", ".join(_code_span(p) for p in paths))
    # The short reasons the plan writes for the comment; a plan from before
    # them shows the first sentence of its rationale.
    why = _short_lines(proposal.get("why")) or [r for r in [_first(proposal.get("rationale"))] if r]
    if len(why) == 1:
        lines.append(f"- **Why:** {why[0]}")
    elif why:
        lines += ["- **Why:**"] + [f"  - {reason}" for reason in why]
    for key, value in proposal.items():
        if key.startswith(_NEXT_STEPS) and value:
            label = _inline(str(key).replace("_", " ").capitalize())
            # Every step, each sentence of a text its own bullet.
            lines += [f"- **{label}:**"] + [f"  {step}" for step in _bullets(value, len(str(value)))]
    return lines + [""]


def _evidence(plan: dict) -> list[str]:
    """The dependency and ecosystem evidence as a short table: each cell is
    the first sentence the plan writes, whole."""
    report = plan["ecosystem_report"]
    rows = [("Dependency graph", _cell(_first(plan["dependency_graph"].get("assessment")) or "queried"))]
    if report["status"] == "available":
        rows.append(("Ecosystem report", f"{link(report['url'], 'report')} (`{_inline(report['revision'])}`): "
                     + _cell(_first(report.get("riscv64_status")) or "read")))
    else:
        rows.append(("Ecosystem report", "none found; the search is recorded"))
    project = plan.get("project")
    channels = project.get("release_channels") if isinstance(project, dict) else None
    for channel in channels if isinstance(channels, list) else []:
        if isinstance(channel, dict):
            rows.append((f"{_cell(channel.get('kind', ''))} {_code_span(channel.get('name', ''))}",
                         _RISCV64.get(channel.get("riscv64"), "unknown")))
    return (["### Dependency and ecosystem evidence", "", "| Item | Result |", "| --- | --- |"]
            + [f"| {name} | {value} |" for name, value in rows] + [""])


def _research_section(plan: dict, category: str, title: str, names: bool = False) -> list[str]:
    record = plan["research"].get(category) or {}
    # The short lines the plan writes for the comment; a plan from before
    # them shows the first whole sentences of the findings.
    lines = [f"- {h}" for h in _short_lines(record.get("highlights"))] or _bullets(record.get("findings"), 3)
    if names:
        people = [_inline(m.get("name", "")) for m in plan.get("maintainers") or [] if isinstance(m, dict)]
        if people:
            lines.append("- People: " + ", ".join(people))
    return [f"### {title}", "", *lines, ""] if lines else []


def _documentation(plan: dict) -> list[str]:
    lines = _research_section(plan, "documentation", "Documentation")
    covered = next((e for e in (plan.get("proposal") or {}).get("path_coverage") or []
                    if isinstance(e, dict) and e.get("area") == "documentation"
                    and isinstance(e.get("paths"), list) and e["paths"]), None)
    if covered and lines:
        lines.insert(len(lines) - 1, "- To update: " + ", ".join(_code_span(p) for p in covered["paths"]))
    return lines


def _proposal_details(plan: dict) -> list[str]:
    """The rest of the proposal, as the plan records it."""
    lines = []
    proposal = plan.get("proposal") or {}
    for key, value in proposal.items():
        if key in ("decision", "admission_class", "allowed_paths", "why") or key.startswith(_NEXT_STEPS):
            continue
        label = _inline(str(key).replace("_", " ").capitalize())
        if isinstance(value, (str, int, float, bool)) or value is None:
            lines.append(f"- **{label}:** {_block(value)}")
        elif key == "path_coverage" and isinstance(value, list):
            lines.append(f"- **{label}:**")
            lines += [f"  - {_coverage(entry)}" for entry in value]
        elif isinstance(value, list):
            lines.append(f"- **{label}:**")
            lines += [f"  - {_block(v, 4)}" for v in value]
    return lines


def _project_details(plan: dict) -> list[str]:
    project = plan.get("project")
    if not isinstance(project, dict):
        return []
    lines = ["**Project**", ""]
    lines.append("- **Languages:** " + _names(project.get("languages")))
    lines.append("- **Build systems:** " + _names(project.get("build_systems")))
    lines.append(f"- **Build and test:** {_block(project.get('build_and_test', ''))}")
    lines.append(f"- **riscv64 toolchain:** {_block(project.get('riscv64_toolchain', ''))}")
    channels = project.get("release_channels")
    channels = channels if isinstance(channels, list) else []
    lines.append("- **Release channels:**" + ("" if channels else " none"))
    for channel in channels:
        if isinstance(channel, dict):
            lines.append(f"  - {_inline(channel.get('kind', ''))} {_code_span(channel.get('name', ''))}: "
                         f"riscv64 {_inline(channel.get('riscv64', ''))} "
                         f"({link(_inline(channel.get('url', '')))})")
    return lines + [""]


def _record_path(task: dict) -> str:
    """Where the ledger keeps the whole plan of this task."""
    return f".state/evidence/plan-{task['contribution_id'].replace('/', '--')}-r{int(task['revision'])}.json"


def _folded(plan: dict) -> list[tuple[str, list[str]]]:
    """The folded sections, each whole: what explains the plan."""
    sections = [("Full summary and proposal", [
        _text(plan["summary"]), "", *_proposal_details(plan), "", *_project_details(plan),
        "**Dependency assessment**", "", _text(plan["dependency_graph"]["assessment"]),
        *(["", _text(plan["ecosystem_report"].get("riscv64_status", ""))]
          if plan["ecosystem_report"]["status"] == "available" else [])])]
    coverage = []
    for category, record in plan["research"].items():
        coverage.append(f"- **{category.replace('_', ' ').title()}**: {_block(record['findings'])}")
        links = [source["url"] for source in record["sources"]]
        if links:
            coverage.append("  Sources: " + ", ".join(link(u) for u in links))
    sections.append((f"Research coverage ({len(plan['research'])} areas)", coverage))
    history = [i for i in plan.get("history") or [] if not _is_other_arch(i)]
    if history:
        sections.append((f"Relevant prior work ({len(history)})",
                         [f"- {item['outcome']}: {link(item['url'])}: {_block(item['decision'])}"
                          for item in history]))
    return sections


def render(plan: dict, task: dict, result: dict) -> str:
    """The plan as a short issue comment: bullets, a table, and the CI the
    plan records. What explains the plan stays on the issue in `<details>`.
    Every text is shown whole: the plan writes the short lines the visible
    part shows, and a comment over its bound loses whole folded sections,
    never part of a text."""
    proposal = plan.get("proposal") or {}
    first = [f"- {h}" for h in _short_lines(plan.get("highlights"))] or _bullets(plan["summary"], 4)
    head = [f"## Porting plan: {_inline(proposal.get('decision', 'planned'))}", "", *first, ""]
    head += _direction(plan) + _ci(plan) + _evidence(plan)
    head += _documentation(plan) + _research_section(plan, "maintainer_reviews", "Maintainer reviews", True)
    tail = [*_details("Result", [f"Verified Result: run `{result['run_id']}`, artifact "
                                 f"`{result['artifact_id']}`."]),
            "Planning only: nothing is submitted upstream.", "",
            plan_marker(task), revision_marker(task), marker(task, result)]
    folded = _folded(plan)

    def assemble() -> str:
        lines = head + [line for title, body in folded for line in _details(title, body)] + tail
        # A person is named, never notified: a bare `@user` becomes a code span.
        # A reference is a code span linked to its page: clickable, and it
        # cross-references nothing.
        return link_references(quiet_mentions(linkify("\n".join(lines))), task.get("upstream"))

    body = assemble()
    while len(body.encode()) > MAX_BODY:
        whole = [i for i, (_, lines) in enumerate(folded) if len(lines) != 1 or not lines[0].startswith("Not shown")]
        if not whole:
            raise CommentError("rendered plan comment exceeds bounded size")
        largest = max(whole, key=lambda i: len("\n".join(folded[i][1])))
        folded[largest] = (folded[largest][0], [
            f"Not shown: too long for one comment. The plan record `{_record_path(task)}` "
            "on the ledger branch holds it whole."])
        body = assemble()
    return body


def request(method: str, path: str, token: str, body: dict | None = None):
    prefix = f"/repos/{CONTROL_REPO}/issues/"
    if method not in ("GET", "POST", "PATCH") or not token or not path.startswith(prefix) or ".." in path:
        raise CommentError("invalid comment API request")
    if method == "GET":
        # A read goes through the HTTP cache of the controller.
        try:
            return collect.Api(token).get(path)
        except collect.CollectError as exc:
            raise CommentError(f"comment API HTTP {exc.status}") from None
    collect.write(method, path, body)
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request("https://api.github.com" + path, data=data, method=method,
                                 headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                                          "Content-Type": "application/json", "X-GitHub-Api-Version": "2022-11-28"})
    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            raw = response.read(2 * 1024 * 1024 + 1)
    except urllib.error.HTTPError as exc:
        raise CommentError(f"comment API HTTP {exc.code}") from None
    if len(raw) > 2 * 1024 * 1024:
        raise CommentError("oversized comment API response")
    return json.loads(raw) if raw else None


def trusted_runtime(env: dict[str, str]) -> bool:
    if env.get("GITHUB_ACTIONS") != "true" or env.get("GITHUB_REPOSITORY") != CONTROL_REPO:
        return False
    if env.get("GITHUB_EVENT_NAME") == "workflow_dispatch" and env.get("GITHUB_WORKFLOW") == "Planner":
        return True
    return (
        env.get("GITHUB_WORKFLOW") == "Controller"
        and env.get("PORTING_PLAN_RECOVERY") == "1"
    )


def _list_comments(number: int, token: str) -> list[dict]:
    """The comments of the issue: one listing, at most `_MAX_PAGES` pages."""
    comments: list[dict] = []
    for page in range(1, _MAX_PAGES + 1):
        found = request("GET", f"/repos/{CONTROL_REPO}/issues/{number}/comments?per_page=100&page={page}", token)
        found = found if isinstance(found, list) else []
        comments += found
        if len(found) < 100:
            return comments
    raise CommentError("too many issue comments to search for the plan comment")


def _plan_comment(comments: list[dict], task: dict, author: str) -> dict | None:
    """The newest App-authored plan comment of the contribution, or None.
    A comment by anyone else is never a candidate, whatever it carries. A
    comment posted before the stable marker existed carries only a Result
    marker; the issue is the contribution's, so it counts as well."""
    mine = plan_marker(task)
    found = [c for c in comments if (c.get("user") or {}).get("login") == author
             and (mine in (c.get("body") or "") or _RESULT_MARKER in (c.get("body") or ""))]
    return max(found, key=lambda c: int(c["id"])) if found else None


def publish(plan: dict, proposal: dict, task: dict, result: dict, token: str, run_id: str,
            expected_author: str | None = None, today: str | None = None) -> dict:
    validate(plan, proposal, task)
    for key in ("run_id", "artifact_id", "digest"):
        if not result.get(key):
            raise CommentError(f"verified Result missing {key}")
    if not expected_author:
        raise CommentError("the App author of the plan comment is required")
    number = int(task["tracking_issue"])
    base = render(plan, task, result)
    current = _plan_comment(_list_comments(number, token), task, expected_author)
    if current is not None and marker(task, result) in (current.get("body") or ""):
        # The comment already shows this Result: nothing changes, so a rerun
        # keeps the update line it has.
        body, comment = current["body"], current
        if _UPDATE_LINE.sub("", body, count=1) != base:
            raise CommentError("the plan comment of this Result differs from the verified Result")
    elif current is not None and shown_revision(current.get("body")) > int(task["revision"]):
        # Never regress a plan: the comment shows a later revision.
        print(f"plan comment {current['id']} shows revision {shown_revision(current.get('body'))}, "
              f"newer than {task['revision']}: left unchanged")
        observed = request("GET", f"/repos/{CONTROL_REPO}/issues/comments/{current['id']}", token)
        return {"schema_version": 1, "status": "stale", "contribution_id": task["contribution_id"],
                "revision": task["revision"], "run_id": str(result["run_id"]),
                "artifact_id": result["artifact_id"], "comment_id": observed["id"],
                "comment_url": observed["html_url"], "notification_run_id": int(run_id)}
    elif current is not None:
        body = update_line(today or datetime.now(timezone.utc).strftime("%Y-%m-%d")) + base
        comment = request("PATCH", f"/repos/{CONTROL_REPO}/issues/comments/{current['id']}", token, {"body": body})
    else:
        body = base
        comment = request("POST", f"/repos/{CONTROL_REPO}/issues/{number}/comments", token, {"body": body})
    observed = request("GET", f"/repos/{CONTROL_REPO}/issues/comments/{comment['id']}", token)
    if observed.get("body") != body or (observed.get("user") or {}).get("login") != expected_author:
        raise CommentError("comment readback does not match verified Result and App author")
    return {"schema_version": 1, "status": "published", "contribution_id": task["contribution_id"],
            "revision": task["revision"], "run_id": str(result["run_id"]),
            "artifact_id": result["artifact_id"], "comment_id": observed["id"],
            "comment_url": observed["html_url"], "content_digest": hashlib.sha256(body.encode()).hexdigest(),
            "notification_run_id": int(run_id)}


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("plan", "proposal", "task", "result"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if not trusted_runtime(os.environ):
        raise CommentError("plan comments require a trusted porting Result workflow")
    values = [json.loads(getattr(args, name).read_text()) for name in ("plan", "proposal", "task", "result")]
    receipt = publish(*values, os.environ.get("GH_TOKEN", ""), os.environ["GITHUB_RUN_ID"],
                      os.environ.get("PORTING_COMMENT_AUTHOR") or None)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(receipt, indent=2))
