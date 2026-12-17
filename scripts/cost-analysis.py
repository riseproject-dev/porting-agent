#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Report the model cost of Worker and Planner runs, per run and per tracking issue.

The script lists the runs of `worker.lock.yml` and `planner.lock.yml` with the
`gh` CLI, downloads their `usage` artifact (and, when that artifact holds no
session log, their `agent` artifact) into a cache directory, prices the token
usage each run records, and prints Markdown tables or JSON.

Token usage, per run:

- main agent: the `context.inference` records of `usage/aw_session.jsonl`, or,
  when the run has no such log, the assistant `message_end` records of the Pi
  stream log `sandbox/agent/logs/pi-streaming.jsonl` in the `agent` artifact;
- subagents: the `totalChildUsage` of each `subagent` tool call, counted once
  per call.

Both count cached input apart from uncached input and include thinking tokens
in the output. When the API proxy log (`agent/token_usage.jsonl`) records more
requests than these records cover (a run cut short), the run is also priced
from the proxy log and the larger cost is kept; such runs are marked
`estimated`.

Only runs whose model (`aw_info.json`) contains `--model` are reported.
Prices are USD per million tokens and default to the ones Pi applies to
gemini-4-neon. The script needs `gh` authenticated with read access to the
repository's Actions; it calls no model.

Examples, from the repository root:

    python3 scripts/cost-analysis.py
    python3 scripts/cost-analysis.py --since 2026-12-10 --runs
    python3 scripts/cost-analysis.py --format json > costs.json
"""

from __future__ import annotations

import argparse
import collections
import glob
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

WORKFLOWS = (("planner", "planner.lock.yml"), ("worker", "worker.lock.yml"))
TITLE = re.compile(r"(?P<project>.+?)/(?P<issue>\d+)@g\d+\.r\d+(?:\.\w+)?:(?P<kind>\w+)")
STREAM = os.path.join("sandbox", "agent", "logs", "pi-streaming.jsonl")


def gh(*args: str) -> str:
    return subprocess.run(["gh", *args], check=True, capture_output=True, text=True).stdout


def list_runs(repo: str, since: str | None) -> list[dict]:
    runs = []
    for wf, file in WORKFLOWS:
        out = gh("run", "list", "-R", repo, "-w", file, "-L", "5000", "--json",
                 "databaseId,displayTitle,status,conclusion,createdAt")
        for r in json.loads(out):
            if r["status"] != "completed" or (since and r["createdAt"] < since):
                continue
            r["wf"] = wf
            runs.append(r)
    return runs


def download(repo: str, run_id: str, name: str, dest: str, keep: tuple[str, ...] = ()) -> bool:
    """Download artifact `name` of a run into `dest` once; False when it has none."""
    marker = dest + ".none"
    if os.path.isdir(dest):
        return True
    if os.path.exists(marker):
        return False
    tmp = dest + ".tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    for _ in range(3):
        proc = subprocess.run(["gh", "run", "download", run_id, "-R", repo, "-n", name, "-D", tmp],
                              capture_output=True, text=True)
        if proc.returncode == 0:
            break
        shutil.rmtree(tmp, ignore_errors=True)
        if "no artifact matches" in proc.stderr or "no valid artifacts" in proc.stderr:
            open(marker, "w").close()
            return False
    else:
        print(f"warning: run {run_id}: cannot download {name}: {proc.stderr.strip()[:200]}", file=sys.stderr)
        return False
    if keep:
        for root, _, files in os.walk(tmp):
            for f in files:
                path = os.path.join(root, f)
                if os.path.relpath(path, tmp) not in keep:
                    os.remove(path)
    os.rename(tmp, dest)
    return True


def children_of(obj, acc: dict) -> None:
    """Collect the outermost `totalChildUsage` objects, keyed by subagent run id."""
    if isinstance(obj, dict):
        usage = obj.get("totalChildUsage")
        if isinstance(usage, dict):
            acc[obj.get("runId") or json.dumps(usage, sort_keys=True)] = usage
            return
        for v in obj.values():
            children_of(v, acc)
    elif isinstance(obj, list):
        for v in obj:
            children_of(v, acc)
    elif isinstance(obj, str) and "totalChildUsage" in obj:
        try:
            children_of(json.loads(obj), acc)
        except ValueError:
            for m in re.finditer(r'"totalChildUsage":(\{[^{}]*\})', obj):
                usage = json.loads(m.group(1))
                acc[json.dumps(usage, sort_keys=True)] = usage


def records(path: str):
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                yield line, json.loads(line)
            except ValueError:
                continue


def measure(usage_dir: str, agent_dir: str | None) -> dict:
    """Token counts of one run: main agent, subagents, and the proxy log."""
    main = collections.Counter()
    children: dict = {}
    stream = os.path.join(agent_dir, STREAM) if agent_dir else None
    session = os.path.join(usage_dir, "aw_session.jsonl")
    if stream and os.path.exists(stream):
        for line, e in records(stream):
            if e.get("type") == "message_end" and (e.get("message") or {}).get("role") == "assistant":
                u = e["message"].get("usage") or {}
                main["in"] += u.get("input", 0)
                main["cache"] += u.get("cacheRead", 0)
                main["out"] += u.get("output", 0)
                main["turns"] += 1
            elif e.get("type") == "tool_execution_end" and "totalChildUsage" in line:
                children_of(e, children)
    elif os.path.exists(session):
        for line, e in records(session):
            if e.get("type") == "context.inference":
                u = e["data"].get("usage") or {}
                cached = u.get("cacheReadInputTokens", 0)
                uncached = u.get("inputTokens", 0) - (cached if u.get("inputTokensIncludeCache") else 0)
                main["in"] += uncached
                main["cache"] += cached
                main["out"] += u.get("outputTokens", 0)
                main["turns"] += 1
            elif e.get("type") == "tool.execution_complete" and "totalChildUsage" in line:
                children_of(e, children)
    else:
        return {}
    child = collections.Counter()
    for u in children.values():
        child["in"] += u.get("input", 0)
        child["cache"] += u.get("cacheRead", 0)
        child["out"] += u.get("output", 0)
        child["turns"] += u.get("turns", 0)
    proxy = collections.Counter()
    proxy_path = os.path.join(usage_dir, "agent", "token_usage.jsonl")
    if os.path.exists(proxy_path):
        for _, e in records(proxy_path):
            cached = e.get("cache_read_tokens", 0)
            proxy["in"] += e.get("input_tokens", 0) - cached
            proxy["cache"] += cached
            proxy["out"] += e.get("output_tokens", 0)
            proxy["turns"] += 1
    return {"main": dict(main), "child": dict(child), "subagent_calls": len(children), "proxy": dict(proxy)}


def needs_agent_artifact(usage_dir: str) -> bool:
    return not os.path.exists(os.path.join(usage_dir, "aw_session.jsonl")) or not os.path.exists(
        os.path.join(usage_dir, "agent_usage.json"))


def collect(args) -> list[dict]:
    runs = list_runs(args.repo, args.since)
    if args.verbose:
        counts = collections.Counter(r["wf"] for r in runs)
        print(f"listed {len(runs)} completed runs: "
              + ", ".join(f"{counts[wf]} {wf}" for wf, _ in WORKFLOWS), file=sys.stderr)
    base = os.path.join(args.cache, args.repo.replace("/", "--"))
    os.makedirs(base, exist_ok=True)

    def fetch(r):
        rid = str(r["databaseId"])
        usage_dir = os.path.join(base, rid, "usage")
        os.makedirs(os.path.dirname(usage_dir), exist_ok=True)
        r["source"] = "cached" if os.path.isdir(usage_dir) else "downloaded"
        if not download(args.repo, rid, "usage", usage_dir):
            r["source"] = "no usage artifact"
            return
        try:
            model = json.load(open(os.path.join(usage_dir, "aw_info.json"))).get("model") or ""
        except (OSError, ValueError):
            model = ""
        r["model"] = model
        if args.model in model and needs_agent_artifact(usage_dir):
            agent_dir = os.path.join(base, rid, "agent")
            cached = os.path.isdir(agent_dir)
            if download(args.repo, rid, "agent", agent_dir, keep=(STREAM,)):
                r["source"] += ", agent " + ("cached" if cached else "downloaded")

    with ThreadPoolExecutor(args.jobs) as pool:
        list(pool.map(fetch, runs))

    phases = {}
    for path in glob.glob(os.path.join(args.state, "contributions", "*.json")):
        try:
            c = json.load(open(path))
            phases[c["contribution_id"]] = c.get("phase")
        except (OSError, ValueError, KeyError):
            continue

    p_in, p_cache, p_out = args.price_input, args.price_cached, args.price_output

    def price(t):
        return (t.get("in", 0) * p_in + t.get("cache", 0) * p_cache + t.get("out", 0) * p_out) / 1e6

    def log(r, outcome):
        if args.verbose:
            print(f"{r['databaseId']} {r['createdAt'][:16]} {r['wf']:7} {r['displayTitle']} "
                  f"[{r.get('source', '?')}; model {r.get('model') or '?'}] {outcome}", file=sys.stderr)

    out = []
    for r in runs:
        if "model" not in r:
            log(r, "skipped: no usage artifact")
            continue
        if args.model not in r["model"]:
            log(r, f"skipped: model does not contain {args.model!r}")
            continue
        rid = str(r["databaseId"])
        agent_dir = os.path.join(base, rid, "agent")
        m = measure(os.path.join(base, rid, "usage"), agent_dir if os.path.isdir(agent_dir) else None)
        if not m:
            print(f"warning: run {rid}: no usage records, skipped", file=sys.stderr)
            continue
        t = TITLE.match(r["displayTitle"])
        project, issue, kind = (t["project"], int(t["issue"]), t["kind"]) if t else ("?", None, "?")
        main_cost, child_cost = price(m["main"]), price(m["child"])
        cost, estimated = main_cost + child_cost, False
        covered = m["main"].get("turns", 0) + m["child"].get("turns", 0)
        if m["proxy"].get("turns") and m["proxy"]["turns"] != covered and price(m["proxy"]) > cost:
            cost, estimated = price(m["proxy"]), True
        log(r, f"${cost:.2f} (main ${main_cost:.2f} in {m['main'].get('turns', 0)} turns, subagents "
               f"${child_cost:.2f} in {m['subagent_calls']} calls){' estimated' if estimated else ''}")
        out.append({
            "run": rid, "url": f"https://github.com/{args.repo}/actions/runs/{rid}",
            "workflow": r["wf"], "title": r["displayTitle"], "created": r["createdAt"],
            "conclusion": r["conclusion"], "model": r["model"], "project": project,
            "issue": issue, "kind": kind, "phase": phases.get(f"{project}/{issue}", "(not in ledger)"),
            "main_turns": m["main"].get("turns", 0), "subagent_calls": m["subagent_calls"],
            "tokens": {"main": m["main"], "subagents": m["child"]},
            "main_cost": round(main_cost, 6), "subagent_cost": round(child_cost, 6),
            "cost": round(cost, 6), "estimated": estimated,
        })
    out.sort(key=lambda r: r["created"])
    return out


class Table:
    """A Markdown table; `numeric` names the columns aligned right on a terminal."""

    def __init__(self, title: str, headers: list[str], numeric: set[int]):
        self.title, self.headers, self.numeric, self.rows = title, headers, numeric, []

    def add(self, *cells) -> None:
        self.rows.append([str(c) for c in cells])

    def render(self, aligned: bool) -> list[str]:
        rows = [[re.sub(r"\*\*(.*?)\*\*", r"\1", c) if aligned else c for c in r] for r in self.rows]
        if not aligned:
            return [f"## {self.title}", "", "| " + " | ".join(self.headers) + " |",
                    "| " + " | ".join("---" for _ in self.headers) + " |",
                    *("| " + " | ".join(r) + " |" for r in rows)]
        widths = [max(len(c) for c in col) for col in zip(self.headers, *rows)]

        def line(cells):
            return "| " + " | ".join(c.rjust(w) if i in self.numeric else c.ljust(w)
                                     for i, (c, w) in enumerate(zip(cells, widths))) + " |"

        rule = "| " + " | ".join(("-" * (w - 1) + ":") if i in self.numeric else "-" * w
                                 for i, w in enumerate(widths)) + " |"
        return [f"## {self.title}", "", line(self.headers), rule, *(line(r) for r in rows)]


def markdown(runs: list[dict], with_runs: bool, aligned: bool = False) -> str:
    """The report as Markdown; `aligned` pads the columns for a terminal."""
    if not runs:
        return "No runs match.\n"
    total = sum(r["cost"] for r in runs)
    tables = []

    t = Table("Cost per workflow", ["Workflow", "Runs", "Total $", "Mean $/run", "Median $/run", "Max $/run",
                                    "Share"], {1, 2, 3, 4, 5, 6})
    for wf, _ in WORKFLOWS:
        c = [r["cost"] for r in runs if r["workflow"] == wf]
        if c:
            t.add(wf, len(c), f"{sum(c):.2f}", f"{statistics.mean(c):.2f}", f"{statistics.median(c):.2f}",
                  f"{max(c):.2f}", f"{100 * sum(c) / total:.0f}%")
    t.add("**all**", len(runs), f"**{total:.2f}**", f"{total / len(runs):.2f}", "", "", "100%")
    tables.append(t)

    t = Table("Cost per task kind", ["Workflow", "Task kind", "Runs", "Total $", "Mean $/run", "Subagent share"],
              {2, 3, 4, 5})
    kinds = collections.defaultdict(list)
    for r in runs:
        kinds[(r["workflow"], r["kind"])].append(r)
    for (wf, kind), rs in sorted(kinds.items(), key=lambda kv: -sum(r["cost"] for r in kv[1])):
        c = sum(r["cost"] for r in rs)
        sub = sum(r["subagent_cost"] for r in rs)
        t.add(wf, kind, len(rs), f"{c:.2f}", f"{c / len(rs):.2f}", f"{100 * sub / c:.0f}%" if c else "-")
    tables.append(t)

    t = Table("Cost per tracking issue", ["Issue", "Project", "Phase", "Planner $ (runs)", "Worker $ (runs)",
                                          "Total $"], {0, 3, 4, 5})
    issues = collections.defaultdict(list)
    for r in runs:
        issues[(r["issue"], r["project"])].append(r)
    for (issue, project), rs in sorted(issues.items(), key=lambda kv: -sum(r["cost"] for r in kv[1])):
        cells = []
        for wf, _ in WORKFLOWS:
            sel = [r["cost"] for r in rs if r["workflow"] == wf]
            cells.append(f"{sum(sel):.2f} ({len(sel)})")
        t.add(f"#{issue}", project.replace("--", "/", 1), rs[0]["phase"], *cells,
              f"**{sum(r['cost'] for r in rs):.2f}**")
    tables.append(t)

    if with_runs:
        t = Table("Cost per run", ["Run", "Date", "Workflow", "Task", "Conclusion", "Main turns", "Subagent calls",
                                   "Main $", "Subagent $", "Total $"], {5, 6, 7, 8, 9})
        for r in runs:
            t.add(r["run"] if aligned else f"[{r['run']}]({r['url']})", r["created"][:10], r["workflow"],
                  r["title"], r["conclusion"], r["main_turns"], r["subagent_calls"], f"{r['main_cost']:.2f}",
                  f"{r['subagent_cost']:.2f}", f"{r['cost']:.2f}" + (" (est.)" if r["estimated"] else ""))

    estimated = [r for r in runs if r["estimated"]]
    note = (f"Runs: {len(runs)}, from {runs[0]['created'][:10]} to {runs[-1]['created'][:10]}. "
            f"Estimated from the proxy log: {len(estimated)} runs, ${sum(r['cost'] for r in estimated):.2f}.")
    lines = []
    for table in tables:
        lines += table.render(aligned) + [""]
    lines += [note, ""]
    if with_runs:
        lines += t.render(aligned) + [""]
    return "\n".join(lines)


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--repo", default="riseproject-dev/porting-agent", help="owner/name of the repository")
    p.add_argument("--state", default=".state", help="ledger directory, for the phase of each contribution")
    p.add_argument("--cache", default=os.path.join(os.path.expanduser("~"), ".cache", "porting-agent-cost"),
                   help="where downloaded artifacts are kept between invocations")
    p.add_argument("--since", help="only runs created at or after this ISO date or time")
    p.add_argument("--model", default="gemini", help="only runs whose model contains this text")
    p.add_argument("--price-input", type=float, default=3.0, help="USD per million uncached input tokens")
    p.add_argument("--price-cached", type=float, default=0.15, help="USD per million cached input tokens")
    p.add_argument("--price-output", type=float, default=15.0, help="USD per million output tokens")
    p.add_argument("--format", choices=("markdown", "json"), default="markdown",
                   help="markdown (default; columns are padded when stdout is a terminal) or json")
    p.add_argument("--runs", action="store_true", help="also print one Markdown row per run")
    p.add_argument("--jobs", type=int, default=6, help="parallel artifact downloads")
    p.add_argument("-v", "--verbose", action="store_true",
                   help="print to stderr one line per workflow run read: its artifacts, model, and cost or why it is skipped")
    args = p.parse_args()
    if shutil.which("gh") is None:
        p.error("the gh CLI is required")
    runs = collect(args)
    if args.verbose:
        print(f"{len(runs)} runs priced", file=sys.stderr)
    if args.format == "json":
        json.dump(runs, sys.stdout, indent=1)
        sys.stdout.write("\n")
    else:
        sys.stdout.write(markdown(runs, args.runs, aligned=sys.stdout.isatty()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
