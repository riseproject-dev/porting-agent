# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Whether the MCP gateway kept an agent from finishing its Claim.

The planner and the worker finish their Claim through the `work-queue` MCP
server (`work_queue_claim_finish`), which writes the finish intent that the
`safe_outputs` job processes (`work-queue.finish.jsonl` in the agent
artifact). The gateway's information flow control (DIFC) can deny that call:
a guard that labels the agent from what it reads raises the integrity the
agent requires above that of the unlabeled `work-queue` and `safeoutputs`
servers, and every later call to them is refused (`[DIFC-DENIED]` in the
server's gateway log, a `DIFC_FILTERED` event in `rpc-messages.jsonl`).

A run whose agent left no finish intent while the gateway denied it a call
to one of those servers could not complete its Claim for a failure of the
pipeline, not of the contribution. The step ``STEP`` of the `safe_outputs`
job of both workflows fails for exactly that observation, before the gates
that judge what the agent delivered, so ``pipeline_failure.classify`` holds
and relaunches the task free (``pipeline_failure.SAFE_OUTPUTS_STEPS``). A
missing finish intent with no such denial is left to those gates, and stays
the task's.

Both observations come from the agent artifact. The gateway writes its logs,
but the planner and the worker run unsandboxed and could write the same
files: a forged denial buys only the bounded free relaunches of the
pipeline-failure hold, never a completion, since the native queue still
authenticates every intent and the gates still judge every Result."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

# The step of the `safe_outputs` job of `planner.md` and `worker.md` that runs
# ``main``. `pipeline_failure.SAFE_OUTPUTS_STEPS` names it.
STEP = "Check that the gateway let the agent finish its Claim"
FINISH = "work-queue.finish.jsonl"
# The servers a run must reach to complete its Claim and deliver its Result.
QUEUE_SERVERS = frozenset({"work-queue", "safeoutputs"})
# Bounds on what is read from the artifact.
MAX_FINISH_BYTES = 1024 * 1024
MAX_LOG_BYTES = 64 * 1024 * 1024
MAX_LOGS = 64
_DENIED = re.compile(r"\[DIFC-DENIED\]\s*(\{.*\})\s*$")


def _regular(path: Path, root: Path) -> bool:
    """Whether ``path`` is a regular file under ``root`` reached through no
    link."""
    if root.is_symlink():
        return False
    try:
        relative = path.relative_to(root)
    except ValueError:
        return False
    current = root
    for part in relative.parts:
        current /= part
        if current.is_symlink():
            return False
    return path.is_file()


def finished(root: Path) -> bool:
    """Whether the agent artifact at ``root`` holds a finish intent."""
    path = root / FINISH
    if not _regular(path, root) or path.stat().st_size > MAX_FINISH_BYTES:
        return False
    for line in path.read_text(errors="replace").splitlines():
        try:
            intent = json.loads(line)
        except ValueError:
            continue
        if isinstance(intent, dict) and intent.get("kind") == "finish":
            return True
    return False


def _lines(path: Path):
    with path.open("rb") as handle:
        read = 0
        for raw in handle:
            read += len(raw)
            if read > MAX_LOG_BYTES:
                return
            yield raw.decode("utf-8", errors="replace")


def _denial(entry: object) -> dict | None:
    if not isinstance(entry, dict):
        return None
    server, tool = entry.get("server_id"), entry.get("tool_name")
    if not isinstance(server, str):
        return None
    return {"server_id": server, "tool_name": tool if isinstance(tool, str) else None}


def denials(root: Path) -> list[dict]:
    """The calls to a server of ``QUEUE_SERVERS`` that the gateway denied, as
    `{"server_id", "tool_name"}`, from the gateway's logs in the agent
    artifact at ``root``: the `[DIFC-DENIED]` lines of the per-server logs
    (`mcp-logs/*.log`) and the `DIFC_FILTERED` events of
    `mcp-logs/rpc-messages.jsonl`."""
    logs = root / "mcp-logs"
    if not logs.is_dir() or logs.is_symlink() or root.is_symlink():
        return []
    found: list[dict] = []
    rpc = logs / "rpc-messages.jsonl"
    if _regular(rpc, root):
        for line in _lines(rpc):
            if "difc" not in line.lower():
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            kind = entry.get("type") or entry.get("event") if isinstance(entry, dict) else None
            if kind in ("DIFC_FILTERED", "difc_filtered"):
                denial = _denial(entry)
                if denial:
                    found.append(denial)
    for path in sorted(logs.glob("*.log"))[:MAX_LOGS]:
        if not _regular(path, root):
            continue
        for line in _lines(path):
            match = _DENIED.search(line)
            if not match:
                continue
            try:
                denial = _denial(json.loads(match.group(1)))
            except ValueError:
                continue
            if denial:
                found.append(denial)
    return [d for d in found if d["server_id"] in QUEUE_SERVERS]


def check(root: Path) -> tuple[bool, str]:
    """``(True, why)`` unless the agent left no finish intent and the gateway
    denied it a call to a server it needs to finish its Claim."""
    if finished(root):
        return True, "the agent staged its finish intent"
    denied = denials(root)
    if not denied:
        return True, ("the agent staged no finish intent and the gateway denied it nothing: "
                      "the gates that follow decide")
    calls = sorted({f"{d['server_id']}/{d['tool_name']}" for d in denied})
    return False, (f"the agent staged no finish intent and the gateway denied it {len(denied)} "
                   f"call(s) to its queue servers ({', '.join(calls[:8])}): a failure of the "
                   "pipeline, not of the contribution")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--agent-root", type=Path, required=True,
                        help="the downloaded `agent` artifact of the run")
    args = parser.parse_args(argv)
    ok, why = check(args.agent_root)
    print(why, file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
