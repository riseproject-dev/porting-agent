# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Launch the planner and worker runs of the committed tasks, and record the
id of each run in the state.

The step "Launch the planner and worker runs of the committed tasks" of
``controller.yml`` runs ``launch`` after the state commit that records the
task file and the launch (``active_task.launched_at``), so that a run reads
its task at a commit that holds it. ``launch`` dispatches one run per entry of
``task_launches`` of the tick report with the workflow dispatch API at
version ``API_VERSION``, which answers with the id of the run it created
(``workflow_run_id``). It writes that id beside the rows as
``active_task.run_id`` (``task_run_recorded``, ``engine.BESIDE_ROW``) into the
checkout, for the record whose active task is that task, launched and with no
run id yet; the next step publishes the records as a second state commit.

A launch that fails does not stop the others, and fails the step: its task
has no run, which the task recovery of a later tick retries.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import collect
import engine
import state
import tasks
from common import CONTROL_REPO, load_policy

# The version of the REST API at which the workflow dispatch API answers
# with the id of the run it created.
API_VERSION = "2026-03-10"
RUN_ID = re.compile(r"[1-9][0-9]{0,19}")
INPUTS = ("contribution_id", "task_id", "revision", "task_file")


class LaunchError(RuntimeError):
    pass


def dispatch(token: str, launch: dict, *,
             opener: Callable[..., Any] = urllib.request.urlopen) -> str:
    """Dispatch the run of ``launch`` (``tasks.launch``) on ``main`` and
    return the id of the run GitHub created. Raises ``LaunchError`` when the
    workflow is not a task workflow, the call fails, or the answer names no
    run."""
    workflow = launch.get("workflow")
    if workflow not in tasks.TASK_WORKFLOWS:
        raise LaunchError(f"unexpected task workflow {str(workflow)[:60]}")
    body = {"ref": "main", "inputs": {name: str(launch[name]) for name in INPUTS}}
    req = urllib.request.Request(
        f"{collect.API}/repos/{CONTROL_REPO}/actions/workflows/{workflow}/dispatches",
        data=json.dumps(body).encode(), method="POST",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                 "Content-Type": "application/json", "User-Agent": "riseproject-porting-agent",
                 "X-GitHub-Api-Version": API_VERSION})
    try:
        with opener(req, timeout=30) as response:
            answer = json.loads(response.read(64 * 1024) or b"null")
    except (OSError, urllib.error.URLError, ValueError) as error:
        raise LaunchError(f"the dispatch of {workflow} failed: {error}") from error
    run_id = str(answer.get("workflow_run_id")) if isinstance(answer, dict) else ""
    if not RUN_ID.fullmatch(run_id):
        raise LaunchError(f"the dispatch of {workflow} answered no run id")
    return run_id


def record(contributions: dict[str, dict], launched: list[dict], *, now: str
           ) -> tuple[list[dict], list[dict]]:
    """The records of ``contributions`` (path -> record) that take the run id
    of their launched task, from ``launched`` (``{"contribution_id",
    "task_id", "run_id"}``), and a report entry per launch."""
    by_id = {c["contribution_id"]: c for c in contributions.values()}
    changed: dict[str, dict] = {}
    report = []
    for item in launched:
        entry = {"contribution": item["contribution_id"], "task": item["task_id"],
                 "run_id": item["run_id"]}
        c = changed.get(item["contribution_id"]) or by_id.get(item["contribution_id"])
        aw = (c or {}).get("active_task") or {}
        if aw.get("dedupe_key") != item["task_id"] or not aw.get("launched_at"):
            report.append(entry | {"decision": "not recorded: the record holds no launched "
                                               "task of this id"})
            continue
        if aw.get("run_id") is not None:
            report.append(entry | {"decision": f"not recorded: run {aw['run_id']} is recorded"})
            continue
        changed[item["contribution_id"]] = engine.record_beside(
            c, "task_run_recorded", now=now, active_task=dict(aw, run_id=item["run_id"]))
        report.append(entry | {"decision": "recorded"})
    return list(changed.values()), report


def launch_all(token: str, launches: list[dict], *,
               opener: Callable[..., Any] = urllib.request.urlopen
               ) -> tuple[list[dict], list[str]]:
    """Dispatch every launch; returns the launched runs and the failures."""
    launched, failures = [], []
    for item in launches:
        try:
            run_id = dispatch(token, item, opener=opener)
        except (LaunchError, KeyError) as error:
            failures.append(f"the launch of the run of {item.get('task_id')} failed: {error}")
            continue
        launched.append({"contribution_id": item["contribution_id"],
                         "task_id": item["task_id"], "run_id": run_id})
    return launched, failures


def main(argv=None) -> int:
    """python -m task_launch launch --report report.json [--root DIR]"""
    import os
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="command", required=True)
    one = sub.add_parser("launch", help="launch the runs of the committed tasks and record "
                                        "their ids in the checkout")
    one.add_argument("--report", type=Path, required=True)
    one.add_argument("--root", type=Path, default=Path("."))
    a = ap.parse_args(argv)
    launches = json.loads(a.report.read_text(encoding="utf-8")).get("task_launches") or []
    token = os.environ.get("GH_TOKEN") or ""
    if launches and not token:
        print("::error::GH_TOKEN is not set: no run is launched")
        return 1
    launched, failures = launch_all(token, launches)
    store = state.StateStore(a.root, load_policy())
    now = datetime.now(timezone.utc).isoformat()
    records, report = record(store.load_all("contributions"), launched, now=now)
    for rec in records:
        store.stage("contributions", rec)
    store.write_staged()
    json.dump(report, sys.stdout, indent=2)
    print()
    for failure in failures:
        print(f"::error::{failure}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
