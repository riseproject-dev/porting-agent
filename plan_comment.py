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
from pathlib import Path

from comment_links import link, linkify
from common import CONTROL_REPO, canonical_json
from plan_gate import validate


class CommentError(ValueError):
    pass


def _text(value, limit=8000):
    return str(value).replace("\x00", "").replace("<!--", "&lt;!--").strip()[:limit]


def _names(values, limit: int) -> str:
    """A bounded list of short names, as one line."""
    values = values if isinstance(values, list) else []
    return ", ".join(_text(v, limit).replace("\n", " ") for v in values[:10]) or "none"


def _coverage(entry) -> str:
    """One path coverage entry as `area: paths (assessment)`."""
    if not isinstance(entry, dict):
        return _text(entry, 500)
    paths = entry.get("paths") if isinstance(entry.get("paths"), list) else []
    shown = ", ".join(f"`{_text(p, 200).replace('`', '')}`" for p in paths[:32]) or "none"
    return (f"{_text(entry.get('area', ''), 40)}: {shown} "
            f"({_text(entry.get('assessment', ''), 1000).replace(chr(10), ' ')})")


def marker(task: dict, result: dict) -> str:
    identity = {"contribution_id": task["contribution_id"], "revision": task["revision"],
                "work_id": result["work_id"], "claim_id": result["claim_id"],
                "artifact_id": result["artifact_id"], "digest": result["digest"]}
    return "<!-- upstreaming-planning-result:" + hashlib.sha256(canonical_json(identity).encode()).hexdigest() + " -->"


_SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9`(])")
_RISCV = re.compile(r"riscv|rv64|risc-v", re.IGNORECASE)
_OTHER_ARCH = re.compile(r"arm64|aarch64", re.IGNORECASE)
# The proposal entries a reader tracks; the others stay in the details.
_NEXT_STEPS = ("next_steps", "required_changes")
_RISCV64 = {"published": "riscv64 published", "absent": "no riscv64", "not_applicable": "n/a"}


def _short(value, limit: int) -> str:
    """One bounded line of text; a cut line ends with an ellipsis."""
    text = " ".join(_text(value, 8000).split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "\u2026"


def _bullets(value, count: int, limit: int = 180) -> list[str]:
    """The first sentences of a text, as short bullets."""
    if isinstance(value, list):
        parts = [_short(v, 8000) for v in value]
    else:
        parts = []
        for part in _SENTENCE.split(" ".join(_text(value, 8000).split())):
            # A very short sentence ("Develop.") reads better with the next.
            if parts and len(parts[-1]) < 15:
                parts[-1] = f"{parts[-1]} {part}"
            else:
                parts.append(part)
    return [f"- {_short(part, limit)}" for part in parts if part.strip()][:count]


def _first(value, limit: int) -> str:
    """The first sentence of a text, bounded."""
    found = _bullets(value, 1, limit)
    return found[0][2:] if found else ""


def _cell(value, limit: int = 160) -> str:
    return _short(value, limit).replace("|", "\\|")


def _code_span(value, limit: int = 200) -> str:
    return f"`{_short(value, limit).replace('`', '')}`"


def _fence(value, info: str = "") -> list[str]:
    """A fenced block whose fence no line of the text can close."""
    body = _text(value, 4000)
    ticks = "`" * max(3, max((len(m) for m in re.findall(r"`+", body)), default=0) + 1)
    return [f"{ticks}{info}", body, ticks]


def _is_other_arch(item: dict) -> bool:
    text = f"{item.get('decision', '')} {item.get('url', '')}"
    return bool(_OTHER_ARCH.search(text)) and not _RISCV.search(text)


def _details(summary: str, body: list[str]) -> list[str]:
    return ["<details>", f"<summary>{summary}</summary>", "", *body, "", "</details>", ""]


def _action(entry) -> str:
    """One workflow action as `name@version` with the pinned hash, if any."""
    name = _text(entry.get("name", ""), 100).replace("`", "")
    version = _text(entry.get("version", ""), 100).replace("`", "")
    sha = entry.get("sha") if re.fullmatch(r"[0-9a-f]{40}", str(entry.get("sha") or "")) else ""
    ref = f"{sha[:12]} ({version})" if sha and version else sha[:12] or version
    return f"`{name}@{ref}`" if ref else f"`{name}`"


def _stock(workflow: dict) -> str:
    """Whether a workflow is, or looks like, a stock generated one."""
    generator = _text(workflow.get("generator", ""), 100).replace("`", "")
    named = f" `{generator}`" if generator else ""
    return {"generated": f"is a stock generated workflow{named}",
            "looks_generated": f"looks like a stock generated workflow{named}",
            }.get(workflow.get("origin"), "is a hand-written workflow")


def _signals(workflow: dict) -> list[str]:
    """The CI signals a plan records for one workflow, each a short phrase."""
    found = []
    setup = workflow.get("toolchain_setup")
    if isinstance(setup, list) and setup:
        found.append("setup: " + ", ".join(_code_span(s, 100) for s in setup[:10]))
    actions = workflow.get("actions")
    if isinstance(actions, list) and actions:
        found.append("actions: " + ", ".join(_action(a) for a in actions[:40] if isinstance(a, dict)))
    runners = workflow.get("runners")
    if isinstance(runners, list) and runners:
        found.append("runners: " + ", ".join(
            _code_span(r.get("label", ""), 100) + (" (custom)" if r.get("custom") else "")
            for r in runners[:20] if isinstance(r, dict)))
    return found


def _ci(plan: dict) -> list[str]:
    """The CI section: only what the plan records. A stock generated
    workflow with a matrix change of one to four lines is one line."""
    ci = plan.get("ci")
    workflows = ci.get("workflows") if isinstance(ci, dict) else None
    if not isinstance(workflows, list) or not workflows:
        return []
    lines = ["### CI", ""]
    for workflow in workflows[:12]:
        if not isinstance(workflow, dict):
            continue
        path = _code_span(workflow.get("path", ""), 200)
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
    for workflow in workflows[:12]:
        if not isinstance(workflow, dict) or not (workflow.get("matrix_excerpt")
                                                  or workflow.get("proposed_change")):
            continue
        lines += ["", f"{_code_span(workflow.get('path', ''), 200)}:"]
        if workflow.get("matrix_excerpt"):
            lines += ["", "Matrix now:", "", *_fence(workflow["matrix_excerpt"], "yaml")]
        if workflow.get("proposed_change"):
            lines += ["", "Proposed change:", "", *_fence(workflow["proposed_change"], "diff")]
    return lines + [""]


def _direction(plan: dict) -> list[str]:
    """The proposed direction a reader tracks: the decision, its scope, why,
    and the next steps. The rest of the proposal is in the details."""
    proposal = plan.get("proposal") or {}
    lines = ["### Proposed direction", "", f"- **Decision:** {_short(proposal.get('decision'), 40)}"]
    if proposal.get("admission_class"):
        lines.append(f"- **Class:** {_short(proposal['admission_class'], 60)}")
    paths = proposal.get("allowed_paths")
    if isinstance(paths, list) and paths:
        lines.append(f"- **Scope:** {len(paths)} path{'s' if len(paths) != 1 else ''}: "
                     + ", ".join(_code_span(p, 120) for p in paths[:6])
                     + (f", and {len(paths) - 6} more" if len(paths) > 6 else ""))
    if _first(proposal.get("rationale"), 240):
        lines.append(f"- **Why:** {_first(proposal['rationale'], 240)}")
    for key, value in proposal.items():
        if key.startswith(_NEXT_STEPS) and value:
            label = _text(str(key).replace("_", " ").capitalize(), 100)
            lines += [f"- **{label}:**"] + [f"  {b}" for b in _bullets(value, 4, 160)]
    return lines + [""]


def _evidence(plan: dict) -> list[str]:
    """The dependency and ecosystem evidence as a short table."""
    report = plan["ecosystem_report"]
    rows = [("Dependency graph", _cell(_first(plan["dependency_graph"].get("assessment"), 120) or "queried", 120))]
    if report["status"] == "available":
        rows.append(("Ecosystem report", f"{link(report['url'], 'report')} (`{_text(report['revision'], 100)}`): "
                     + _cell(_first(report.get("riscv64_status"), 120) or "read")))
    else:
        rows.append(("Ecosystem report", "none found; the search is recorded"))
    project = plan.get("project")
    channels = project.get("release_channels") if isinstance(project, dict) else None
    for channel in (channels if isinstance(channels, list) else [])[:8]:
        if isinstance(channel, dict):
            rows.append((f"{_cell(channel.get('kind', ''), 40)} {_code_span(channel.get('name', ''), 50)}",
                         _RISCV64.get(channel.get("riscv64"), "unknown")))
    return (["### Dependency and ecosystem evidence", "", "| Item | Result |", "| --- | --- |"]
            + [f"| {name} | {value} |" for name, value in rows] + [""])


def _research_section(plan: dict, category: str, title: str, names: bool = False) -> list[str]:
    record = plan["research"].get(category) or {}
    lines = _bullets(record.get("findings"), 3, 200)
    if names:
        people = [_text(m.get("name", ""), 80).replace("\n", " ") for m in plan.get("maintainers") or []
                  if isinstance(m, dict)][:6]
        if people:
            lines.append("- People: " + ", ".join(people))
    return [f"### {title}", "", *lines, ""] if lines else []


def _documentation(plan: dict) -> list[str]:
    lines = _research_section(plan, "documentation", "Documentation")
    covered = next((e for e in (plan.get("proposal") or {}).get("path_coverage") or []
                    if isinstance(e, dict) and e.get("area") == "documentation"
                    and isinstance(e.get("paths"), list) and e["paths"]), None)
    if covered and lines:
        lines.insert(len(lines) - 1, "- To update: " + ", ".join(_code_span(p, 120) for p in covered["paths"][:6]))
    return lines


def _proposal_details(plan: dict) -> list[str]:
    """The rest of the proposal, as the plan records it."""
    lines = []
    proposal = plan.get("proposal") or {}
    for key, value in list(proposal.items())[:20]:
        if key in ("decision", "admission_class", "allowed_paths") or key.startswith(_NEXT_STEPS):
            continue
        label = _text(str(key).replace("_", " ").capitalize(), 100)
        if isinstance(value, (str, int, float, bool)) or value is None:
            lines.append(f"- **{label}:** {_text(value, 2000)}")
        elif key == "path_coverage" and isinstance(value, list):
            lines.append(f"- **{label}:**")
            lines += [f"  - {_coverage(entry)}" for entry in value[:20]]
        elif isinstance(value, list):
            lines.append(f"- **{label}:** " + "; ".join(_text(v, 500) for v in value[:20]))
    return lines


def _project_details(plan: dict) -> list[str]:
    project = plan.get("project")
    if not isinstance(project, dict):
        return []
    lines = ["**Project**", ""]
    lines.append("- **Languages:** " + _names(project.get("languages"), 40))
    lines.append("- **Build systems:** " + _names(project.get("build_systems"), 100))
    lines.append(f"- **Build and test:** {_text(project.get('build_and_test', ''), 2000)}")
    lines.append(f"- **riscv64 toolchain:** {_text(project.get('riscv64_toolchain', ''), 2000)}")
    channels = project.get("release_channels")
    channels = channels if isinstance(channels, list) else []
    lines.append("- **Release channels:**" + ("" if channels else " none"))
    for channel in channels[:20]:
        if isinstance(channel, dict):
            lines.append(f"  - {_text(channel.get('kind', ''), 40)} "
                         f"`{_text(channel.get('name', ''), 200).replace('`', '')}`: "
                         f"riscv64 {_text(channel.get('riscv64', ''), 40)} "
                         f"({link(_text(channel.get('url', ''), 2000))})")
    return lines + [""]


def render(plan: dict, task: dict, result: dict) -> str:
    """The plan as a short issue comment: bullets, a table, and the CI the
    plan records. What explains the plan stays on the issue in `<details>`."""
    proposal = plan.get("proposal") or {}
    highlights = plan.get("highlights")
    first = ([f"- {_short(h, 160)}" for h in highlights[:6]] if isinstance(highlights, list) and highlights
             else _bullets(plan["summary"], 4, 150))
    lines = [f"## Porting plan: {_short(proposal.get('decision', 'planned'), 40)}", "", *first, ""]
    lines += _direction(plan) + _ci(plan) + _evidence(plan)
    lines += _documentation(plan) + _research_section(plan, "maintainer_reviews", "Maintainer reviews", True)
    lines += _details("Full summary and proposal", [
        _text(plan["summary"]), "", *_proposal_details(plan), "", *_project_details(plan),
        "**Dependency assessment**", "", _text(plan["dependency_graph"]["assessment"]),
        *(["", _text(plan["ecosystem_report"].get("riscv64_status", ""))]
          if plan["ecosystem_report"]["status"] == "available" else [])])
    coverage = []
    for category, record in plan["research"].items():
        coverage.append(f"- **{category.replace('_', ' ').title()}**: {_text(record['findings'], 1000)}")
        links = [source["url"] for source in record["sources"][:5]]
        if links:
            coverage.append("  Sources: " + ", ".join(link(u) for u in links))
    lines += _details(f"Research coverage ({len(plan['research'])} areas)", coverage)
    history = [i for i in plan.get("history") or [] if not _is_other_arch(i)]
    if history:
        lines += _details(f"Relevant prior work ({len(history[:30])})",
                          [f"- {item['outcome']}: {link(item['url'])}: {_text(item['decision'], 1000)}"
                           for item in history[:30]])
    lines += _details("Result", [f"Verified native Result: work `{result['work_id']}`, claim "
                                 f"`{result['claim_id']}`, artifact `{result['artifact_id']}`."])
    lines += ["Planning only: nothing is submitted upstream.", "", marker(task, result)]
    body = linkify("\n".join(lines))
    if len(body.encode()) > 60_000:
        raise CommentError("rendered plan comment exceeds bounded size")
    return body


def request(method: str, path: str, token: str, body: dict | None = None):
    prefix = f"/repos/{CONTROL_REPO}/issues/"
    if method not in ("GET", "POST") or not token or not path.startswith(prefix) or ".." in path:
        raise CommentError("invalid comment API request")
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
    if env.get("GITHUB_EVENT_NAME") == "workflow_dispatch" and env.get("GITHUB_WORKFLOW") in (
        "Planner", "Publish Retry"
    ):
        return True
    return (
        env.get("GITHUB_WORKFLOW") == "Controller"
        and env.get("PORTING_PLAN_RECOVERY") == "1"
    )


def publish(plan: dict, proposal: dict, task: dict, result: dict, token: str, run_id: str,
            expected_author: str | None = None) -> dict:
    validate(plan, proposal, task)
    for key in ("work_id", "claim_id", "artifact_id", "digest"):
        if not result.get(key):
            raise CommentError(f"verified Result missing {key}")
    number = int(task["tracking_issue"])
    body = render(plan, task, result)
    identity = marker(task, result)
    comments = request("GET", f"/repos/{CONTROL_REPO}/issues/{number}/comments?per_page=100", token)
    matches = [comment for comment in comments if identity in (comment.get("body") or "")]
    if len(matches) > 1:
        raise CommentError("multiple comments have the exact Result marker")
    created = not matches
    comment = matches[0] if matches else request("POST", f"/repos/{CONTROL_REPO}/issues/{number}/comments", token, {"body": body})
    observed = request("GET", f"/repos/{CONTROL_REPO}/issues/comments/{comment['id']}", token)
    if observed.get("body") != body or created and expected_author and (observed.get("user") or {}).get("login") != expected_author:
        raise CommentError("comment readback does not match verified Result and App author")
    return {"schema_version": 1, "status": "published", "contribution_id": task["contribution_id"],
            "revision": task["revision"], "work_id": result["work_id"], "claim_id": result["claim_id"],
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
