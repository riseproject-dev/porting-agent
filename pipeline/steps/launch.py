# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Launch the planner and worker runs of the committed tasks, and record the
id of each run in the state.

The tick launches a task once its task file and history are on
``origin/main`` (``reconcile.task_launches`` selects them from the committed
state only), so that the run reads its task at a commit that holds it.
``launch_all`` dispatches one run per launch with the workflow dispatch API
at version ``API_VERSION``, which answers with the id of the run it created
(``workflow_run_id``); ``record`` gives the task file of the task
(``.state/evidence/task-<hex>.json``, ``task_build``) that id as ``run_id``,
in the state commit of the same tick. The task file is the record of the task
that outlives it, so the run of every task stays named after the task ended.
A task file without ``run_id`` is not launched yet, and one whose ``run_id``
is ``null`` was launched with a run id nobody knows.

A launch that fails does not stop the others: its task has no run, which the
task recovery of a later tick retries.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from typing import Any, Callable

from pipeline import collect, task_build, tasks
from pipeline.common import CONTROL_REPO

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
    collect.write("POST", f"/repos/{CONTROL_REPO}/actions/workflows/{workflow}/dispatches", body)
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


def record(evidence: dict[str, dict], launched: list[dict]) -> tuple[list[dict], list[dict]]:
    """The task files of ``evidence`` (by evidence id) that take the run id of
    their launched task, from ``launched`` (``{"contribution_id", "task_id",
    "run_id"}``), and a report entry per launch. A task file that has a run
    id keeps it."""
    changed: dict[str, dict] = {}
    report = []
    for item in launched:
        entry = {"contribution": item["contribution_id"], "task": item["task_id"],
                 "run_id": item["run_id"]}
        eid = task_build.evidence_id(item["task_id"])
        task = changed.get(eid) or evidence.get(eid)
        data = (task or {}).get("data") or {}
        if (task or {}).get("kind") != task_build.KIND \
                or data.get("dedupe_key") != item["task_id"] \
                or task.get("contribution_id") != item["contribution_id"]:
            report.append(entry | {"decision": "not recorded: no task file of this task"})
            continue
        if task.get("run_id") is not None:
            report.append(entry | {"decision": f"not recorded: run {task['run_id']} is recorded"})
            continue
        changed[eid] = dict(task, run_id=item["run_id"])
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
        except collect.DryRun as error:
            failures.append(f"the run of {item.get('task_id')} is not launched: {error}")
            continue
        except (LaunchError, KeyError) as error:
            failures.append(f"the launch of the run of {item.get('task_id')} failed: {error}")
            continue
        launched.append({"contribution_id": item["contribution_id"],
                         "task_id": item["task_id"], "run_id": run_id})
    return launched, failures
