# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""``python -m pipeline tick``: move every contribution one tick forward.

A tick has three steps (``_run``):

1. load the policy and the committed ``.state/``;
2. tick every tracking issue (``tick_issue``): the issues that carry the
   intake label and the ones that track a contribution. One thread does
   everything for one issue, and writes what it changed into the checkout.
   A thread pool runs the issues, and nothing passes between them;
3. commit the changed files of ``.state/`` and push them (``pipeline.commit``).

One issue is ticked in this order:

a. read GitHub, once (``read_issue``, ``collect.ReadOnce``);
b. project the committed state onto the issue (``steps.projections``);
c. reconcile (``tick``, ``_tick_issue``): fold what was read into the state,
   make the remote effects that are due (``remote_effects``), then apply the
   commands and decide the next work;
d. launch the task runs whose task file was on ``origin/main`` already, so a
   task allocated by this tick is launched by a later one;
e. write the changed records into the checkout.

Every write to GitHub goes through ``collect.write``: with ``--dry-run`` it
is logged and not sent, and no state is written.

A Result alone never advances the fork head or enters ``waiting_ci``; only a
pushed head that the tick reads on the branch does.
"""

from __future__ import annotations

import contextlib
import copy
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from pipeline import (
    branches,
    ci_logs,
    collect,
    commit,
    conversation,
    effects,
    engine,
    handoff,
    inventory,
    isolation,
    issue_status,
    lifecycle,
    migrate,
    observe_ci,
    output_sync,
    pipeline_failure,
    provisioning,
    report,
    schemas,
    state,
    status_ledger,
    task_build,
    task_history,
    tasks,
    tokens,
    worker_report,
)
from pipeline.common import (
    CONTROL_REPO,
    INTAKE_LABEL,
    REPOSITORY_ROOT,
    load_policy,
    repository_root,
    safe_id,
    scope_covers,
    widen_scope,
)
from pipeline.options import TickOptions
from pipeline.steps import decide, launch, projections
from scripts import ci_rerun, plan_gate, submission

LOG = logging.getLogger("porting.controller")


@dataclass
class Snapshot:
    contributions: dict[str, dict]
    consumed: dict[int, dict]
    evidence: dict[str, dict]
    # What the locked upstream-PR wait already recorded for audit, by
    # contribution: the observation keys of its `record_audit_observation`
    # events, so each observation is recorded once.
    audited: dict[str, set[str]] = field(default_factory=dict)
    # The checkout the state was loaded from: the SHA-256 of a committed
    # evidence file a task file names is that of the file itself.
    root: Path | None = None


@dataclass
class TickOutput:
    staged: list[tuple[str, dict]] = field(default_factory=list)
    report: dict[str, Any] = field(default_factory=dict)
    # The contributions this tick did not process, with the exception of each.
    failures: list[isolation.ContributionFailure] = field(default_factory=list)


# A result artifact of an ended worker run that no tick collected by then (its
# download failed, or the trusted recovery rejected it) is no usable Result: the
# task of the run is then retried.
RESULT_COLLECTION_GRACE_MINUTES = 60
# A wait for a read that failed this tick looks again after this long.
READ_RETRY = timedelta(minutes=10)




def task_run_recovery(contributions: dict[str, dict], *, runs: list[dict] | None,
                      readings: dict[str, dict] | None, now: datetime, policy: dict,
                      skip: frozenset[str] = frozenset(),
                      evidence: dict[str, dict] | None = None,
                      collected: frozenset[str] = frozenset(),
                      pipeline: str | None = None, manual: bool = False,
                      ) -> tuple[list[tuple[str, dict]], list[dict]]:
    """The recovery of every launched task whose run ended, or never started,
    without a usable Result (plan 15.3).

    ``runs`` are the newest planner and worker runs (``collect.task_runs``),
    each named by the task id it was launched for (``tasks.run_name``);
    ``None`` when they could not be listed, and then nothing is decided.
    ``readings`` (``task_run_readings``) holds, by task id, what the completed
    run of a launched task ended with. For each record that holds a task:

    * a task not launched yet (``active_task.launched_at``) waits for its
      launch (``task_launches``); one whose task file cannot be built is held
      with an alert, a failure of the pipeline, not of the contribution;
    * a task not launched yet whose id already names a listed run is spent
      (``task_launches`` never launches it): it ends, whichever tick sees it;
    * a launched task with no run of its name waits
      ``lifecycle.TASK_RUN_START_MINUTES`` from the launch, and is then a
      task whose run never started (its launch failed, or GitHub dropped
      it);
    * a run that has not completed is waited for;
    * a completed run whose Result was collected in this tick
      (``collected``) and left the task requested, or that ended without a
      usable Result (``_result_missing``), ends the task.

    A task that ends this way takes the table's row
    (``decide.terminal_task``): `allocate_task_retry` within
    `failed_tasks` and `task_total`, `exhaust_failed_tasks` once they are
    spent, or, for a run that failed before its agent for a failure of the
    pipeline (or that no runner ever picked up), `reallocate_after_pipeline_failure`
    once ``_pipeline_gate`` releases it, which charges nothing. The fresh
    task is launched like any other once its task file is committed.

    Returns (staged records, report). No model is involved in deciding."""
    staged: list[tuple[str, dict]] = []
    report: list[dict] = []
    iso = now.isoformat()
    pending = sorted(((k, c) for k, c in contributions.items() if c.get("active_task")),
                     key=lambda kc: kc[1]["active_task"]["requested_at"])
    for key, c in pending:
        if c["contribution_id"] in skip:
            continue
        with isolation.contribution(c["contribution_id"], "task_recovery"):
            aw = c["active_task"]
            if c["phase"] == "handoff" and not holds_rewrite_task(c):
                new = engine.record_beside(c, "handoff_task_dropped", now=iso, active_task=None)
                contributions[key] = new
                staged.append(("contributions", new))
                report.append({"contribution": c["contribution_id"], "task": aw["task"],
                               "decision": "cleared obsolete a task at handoff"})
                continue
            entry: dict[str, Any] = {"contribution": c["contribution_id"], "task": aw["task"],
                                     "work": aw["dedupe_key"]}
            launched = _utc(aw.get("launched_at"))
            run = task_run_of(aw["dedupe_key"], runs) if runs is not None else None
            if launched is None and run is None:
                report.append(entry | _unlaunched(c, aw, evidence, now))
                continue
            if launched is None:
                # A run of this name exists, and it is not the run of this
                # task, which was never launched: the id is spent, and
                # `task_launches` never launches it. A fresh task replaces it.
                entry["run"] = run["id"]
                details = {"worker_run": run["id"], "result": "spent"}
                run_state = "spent"
            elif runs is None:
                report.append(entry | {"decision": "waiting: the planner and worker runs could "
                                                   "not be listed this tick"})
                continue
            elif run is None:
                if now - launched < TASK_RUN_START:
                    report.append(entry | {"decision": "waiting for the run of the task to be "
                                                       "listed"})
                    continue
                details = {"result": "unstarted", "launched_at": aw["launched_at"]}
                run_state = "unstarted"
            else:
                entry["run"] = run["id"]
                if run.get("status") != "completed":
                    report.append(entry | {"decision": f"waiting for run {run['id']} "
                                                       f"({run.get('status')})"})
                    continue
                reading = (readings or {}).get(aw["dedupe_key"])
                if aw["dedupe_key"] in collected:
                    details = {"worker_run": run["id"], "result": "collected"}
                elif not isinstance(reading, dict):
                    report.append(entry | _unread_run(run["id"]))
                    continue
                else:
                    gate = _pipeline_gate(reading.get("failure"), aw, pipeline, manual, now)
                    if gate and gate["action"] != "release":
                        report.append(entry | gate["entry"])
                        continue
                    decided, waiting, details = _result_missing(
                        reading.get("result"), collected=aw["dedupe_key"] in collected, now=now)
                    if not decided:
                        report.append(entry | {"decision": waiting})
                        continue
                    if gate:
                        details = details | {"pipeline_failure": gate["details"] | {
                            "release": gate["why"], "free_count": gate["free"]}}
                run_state = "completed"
            new, event, decision = _terminal_task(c, aw, run_state, now=now, policy=policy,
                                                  details=details)
            if new is None:
                report.append(entry | {"decision": decision})
                continue
            contributions[key] = new
            staged.extend([("contributions", new), ("events", event)])
            report.append(entry | {"decision": decision})
    return staged, report


def task_run_of(dedupe_key: str, runs: list[dict]) -> dict | None:
    """The newest run in ``runs`` named by the task id ``dedupe_key``."""
    name = tasks.run_name(dedupe_key)
    found = [r for r in runs if r.get("name") == name]
    return max(found, key=lambda r: r.get("created_at") or "") if found else None


def _unlaunched(c: dict, aw: dict, evidence: dict[str, dict] | None, now: datetime) -> dict:
    """The report fields of a requested task that is not launched yet."""
    if evidence is not None and task_build.evidence_id(aw["dedupe_key"]) not in evidence:
        # When the controller cannot build the task (a task allocated by code
        # that did not check), no run can ever take it, and that is a
        # failure of the pipeline, not of the contribution: nothing is
        # launched, charged or waited for.
        unbuildable = task_build.dry_run(c, evidence)
        if unbuildable:
            why = (f"the task file could not be built: {unbuildable}; a failure of the "
                   "pipeline, not of the contribution")
            return {"decision": f"held: {why}; nothing is launched or charged until the "
                                "pipeline code changes",
                    "held": {"task_file": unbuildable[:300]},
                    "alert": f"{aw['dedupe_key']}: {why}"}
    if _committed_history(aw, evidence) is False:
        requested = _utc(aw.get("requested_at"))
        if requested is not None and now - requested >= HISTORY_WAIT:
            hours = int(HISTORY_WAIT.total_seconds()) // 3600
            return {"decision": "waiting for the history and the task file of the task",
                    "alert": f"{aw['dedupe_key']}: the history or the task file of this task "
                             f"is not recorded {hours} hours after it was requested, so its "
                             "run is not launched; the controller reports of those ticks say "
                             "why"}
        return {"decision": "waiting for the history and the task file of the task"}
    return {"decision": "waiting for its launch"}


def task_launches(contributions: dict[str, dict], out: TickOutput, evidence: dict[str, dict],
                  *, runs: list[dict] | None, policy: dict, now: str,
                  skip: frozenset[str], durable: bool = True) -> list[dict]:
    """Launch the run of every requested task that is not launched yet and
    whose history and task file are committed on ``origin/main``
    (``evidence`` is the committed evidence of the tick, and ``durable``
    says that it is the evidence of ``origin/main``), oldest request first.
    No cap applies to the runs in flight. A task
    file this tick stages is launched by a later tick, once its state commit
    is pushed. Each launch is recorded beside the rows (``task_launched``:
    ``active_task.launched_at``), and the tick launches the run before its
    state commit (``launch.launch_all``). Without the run listing (``runs``
    is ``None``) nothing is launched. Returns the launches
    (``tasks.launch``)."""
    latest = {c["contribution_id"]: c for c in contributions.values()}
    for kind, record in out.staged:
        if kind == "contributions":
            latest[record["contribution_id"]] = record
    if not durable:
        if any(tasks.request_from_active(c) and not c["active_task"].get("launched_at")
               for c in latest.values()):
            out.report["controller"]["alerts"].append({
                "alert": "the committed state of the checkout is not the state of origin/main: "
                         "no task run is launched in this tick"})
        return []
    if runs is None:
        if any(tasks.request_from_active(c) and not c["active_task"].get("launched_at")
               for c in latest.values()):
            out.report["controller"]["alerts"].append({
                "alert": "the planner and worker runs could not be listed: no task run is "
                         "launched in this tick"})
        return []
    listed = {r.get("name") for r in runs}
    launches: list[dict] = []
    waiting = sorted((c for c in latest.values()
                      if c["contribution_id"] not in skip and c.get("active_task")
                      and not c["active_task"].get("launched_at")),
                     key=lambda c: c["active_task"]["requested_at"])
    for c in waiting:
        with isolation.contribution(c["contribution_id"], "task_launch"):
            request = tasks.request_from_active(c)
            if request is None or not _holds_task(c):
                continue
            key = request["dedupe_key"]
            if task_build.evidence_id(key) not in evidence \
                    or task_history.evidence_id(key) not in evidence:
                continue
            if tasks.run_name(key) in listed:
                # A run of this task exists: the task is never launched again.
                continue
            launched = engine.record_beside(c, "task_launched", now=now,
                                            active_task=dict(c["active_task"], launched_at=now))
            contributions[next(k for k, v in contributions.items()
                               if v["contribution_id"] == c["contribution_id"])] = launched
            out.staged.append(("contributions", launched))
            launches.append(tasks.launch(request))
    return launches


# A launched task whose run is not listed this long after the launch is a
# task whose run never started.
TASK_RUN_START = timedelta(minutes=lifecycle.TASK_RUN_START_MINUTES)


def _created(run: dict) -> datetime:
    return datetime.fromisoformat(run["created_at"].replace("Z", "+00:00"))


# The free relaunches of a task that failed before its agent for the pipeline,
# at one version of the pipeline code: the task waits this long after the
# failure ended for the first, the second and the third, and then stays held
# until the code changes or a human launches the controller. A transient
# failure of the pipeline (a registry that did not answer, a gateway that did
# not start) heals by itself; one that does not stops costing runs.
PIPELINE_RELEASE_BACKOFF = (timedelta(minutes=30), timedelta(hours=2), timedelta(hours=8))


def _utc(text: object) -> datetime | None:
    """``text`` as an aware UTC time, or ``None`` when it is not one."""
    try:
        value = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return value.astimezone(timezone.utc) if value.tzinfo is not None else None


def _pipeline_details(reading: dict) -> dict:
    return {key: reading.get(key) for key in ("run_id", "job", "step", "version")}


def _pipeline_gate(reading: dict | None, aw: dict, pipeline: str | None, manual: bool,
                   now: datetime, kind: str = "task") -> dict | None:
    """What to do with ``reading``, the failure of the run of the task, or
    ``None`` when it is not a failure of the
    pipeline (the task's own failure is decided as ever). The result has an
    ``action``:

    * ``hold``: nothing is launched, staged or charged; ``entry`` is the
      report entry (an alert that names the time of the next free
      relaunch while one remains);
    * ``wait``: the version of the pipeline code is not known, so the failure
      is neither held nor released, and the controller looks again soon;
    * ``release``: launch again, or reallocate a cancelled graph, without
      charging the task. ``why`` is ``manual`` (a human launched the
      controller), ``changed`` (the code is not the version the run ran), or
      ``timed`` (the backoff of a free relaunch passed); ``free`` is the
      number of free relaunches made at this version with this one, and
      ``floor`` the time the release is counted from."""
    if not (reading or {}).get("pipeline"):
        return None
    where = f"{reading.get('job')}/{reading.get('step')}"
    version = reading.get("version")
    how = f"failed before its agent ({where})"
    if reading.get("step") == pipeline_failure.PROVIDER_STEP:
        how = "failed with no request answered by the model provider"
    if reading.get("step") == pipeline_failure.PROVIDER_CUT_STEP:
        how = "ended without a Result when the model provider refused a request"
    text = (f"{kind} run {reading.get('run_id')} {how}, a failure of "
            f"the pipeline at version {str(version)[:12]}")
    details = _pipeline_details(reading)
    # A release is counted from the time the failed run ended.
    since = _utc(reading.get("ended_at")) or datetime.min.replace(tzinfo=timezone.utc)
    if manual:
        return {"action": "release", "why": "manual", "free": None, "floor": since,
                "details": details}
    if pipeline is None or version is None:
        return {"action": "wait", "entry": {
            "decision": f"waiting: {text}, and the version of the pipeline code is not known, "
                        "so it is neither held nor released",
            "held": details,
            "alert": f"{text}: the version of the pipeline code could not be read, so the task "
                     "is neither held nor released; it is looked at again by the next "
                     "controller run"}}
    if version != pipeline:
        return {"action": "release", "why": "changed", "free": None, "floor": since,
                "details": details}
    stored = aw.get("pipeline_free") or {}
    used = (int(stored.get("count") or 0) if stored.get("version") == version else 0) \
        + max(int(reading.get("count") or 1) - 1, 0)
    ended = _utc(reading.get("ended_at"))
    left = len(PIPELINE_RELEASE_BACKOFF) - used
    due = ended + PIPELINE_RELEASE_BACKOFF[used] if left > 0 and ended is not None else None
    if left > 0 and ended is None:
        due = now + READ_RETRY
    if due is not None and now >= due:
        return {"action": "release", "why": "timed", "free": used + 1, "floor": due,
                "details": details | {"free_relaunch": used + 1}}
    entry = {"held": details, "alert": f"{text}, which is not the fault of the task: "}
    if due is not None:
        entry["decision"] = (f"held: {text}; the task is not charged and is launched again free "
                             f"after {PIPELINE_RELEASE_BACKOFF[used]} (free relaunch {used + 1} "
                             f"of {len(PIPELINE_RELEASE_BACKOFF)}), or once the pipeline code "
                             "changes or a human launches the controller")
        entry["alert"] += (f"it is launched again free at {due.isoformat()} (free relaunch "
                           f"{used + 1} of {len(PIPELINE_RELEASE_BACKOFF)}), or once the pipeline "
                           "code changes or a human launches the controller")
    else:
        entry["decision"] = (f"held: {text}; the {len(PIPELINE_RELEASE_BACKOFF)} free relaunches "
                             "at this version are spent, and the task is launched again once the "
                             "pipeline code changes or a human launches the controller")
        entry["alert"] += (f"its {len(PIPELINE_RELEASE_BACKOFF)} free relaunches at this version "
                           "are spent; nothing is retried until the pipeline code changes or a "
                           "human launches the controller")
    return {"action": "hold", "entry": entry}


def _unread_run(run_id: str) -> dict:
    """The report fields of a task whose completed run could not be read."""
    return {"decision": f"waiting: run {run_id} of the task was not read, so a failure of the "
                        "pipeline is neither held nor released",
            "alert": f"run {run_id} of the task could not be read (or the version of the "
                     "pipeline code it ran), so a failure of the pipeline is neither held nor "
                     "released; it is looked at again by the next controller run"}


def _result_missing(reading: dict | None, *, collected: bool, now: datetime
                    ) -> tuple[bool, str, dict]:
    """Whether the completed run of a task, read as ``reading``
    (``collect.worker_run_result`` with the marks of ``task_run_readings``),
    ended without a usable Result: (decided, the report decision while it is
    not, the event details once it is).

    * A publication collected in this tick names the task (``collected``):
      at once. Its Result was folded, recorded late or already processed,
      and the task still held has no usable Result.
    * A run that GitHub no longer has, or that ended without an unexpired
      ``porting-publication`` artifact: at once, and so does an artifact the
      collector marked as never collectable (``never_collected``) or one an
      earlier tick processed; an artifact on an ended run whose download
      failed is waited for ``RESULT_COLLECTION_GRACE_MINUTES`` after the run
      ended."""
    if collected:
        return True, "", {"result": "collected"}
    if not isinstance(reading, dict):
        return False, "waiting: the run of the task was not read", {}
    status = reading.get("status")
    run_id = reading.get("run_id")
    details = {"worker_run": run_id, "run_conclusion": reading.get("conclusion")}
    if status == "gone" or (status == "completed" and reading.get("publication") is False):
        return True, "", details | {"result": "missing"}
    if status != "completed":
        return False, f"waiting for run {run_id} to deliver its Result", {}
    if reading.get("processed"):
        return True, "", details | {"result": "collected"}
    if reading.get("never_collected"):
        return True, "", details | {"result": "uncollected",
                                    "never_collected": reading["never_collected"]}
    ended = _utc(reading.get("ended_at"))
    if ended is not None and now - ended < timedelta(minutes=RESULT_COLLECTION_GRACE_MINUTES):
        return False, (f"waiting for the Result of run {run_id} to be collected "
                       f"(at most {RESULT_COLLECTION_GRACE_MINUTES} minutes after the run "
                       "ended)"), {}
    return True, "", details | {"result": "uncollected"}


def uncollected_runs(directory: str | None) -> dict[str, str]:
    """The runs of ``directory`` whose Result the collector could not collect
    (``inventory``, the lines ``<run> <reason>`` of ``.uncollected``):
    ``rejected`` (the trusted recovery rejected its artifact, or it is
    incomplete), ``ambiguous`` (more than one publication artifact), or
    ``download_failed``."""
    path = Path(directory) / ".uncollected" if directory else None
    if path is None or not path.is_file():
        return {}
    found = (line.partition(" ") for line in path.read_text().splitlines())
    return {run: reason for run, _, reason in found
            if re.fullmatch(r"[1-9][0-9]{0,19}", run)
            and reason in ("rejected", "ambiguous", "download_failed")}


def processed_runs(directory: str | None) -> frozenset[str]:
    """The ids of the runs whose publication artifact the collector did not
    download because a record already holds it in ``processed_results``
    (``.processed``, lines ``<run> <artifact id>``). Such a Result was folded,
    or recorded as a late effect, by an earlier tick."""
    path = Path(directory) / ".processed" if directory else None
    if path is None or not path.is_file():
        return frozenset()
    return frozenset(line.split()[0] for line in path.read_text().splitlines()
                     if re.fullmatch(r"[1-9][0-9]{0,19} [0-9]+", line.strip()))


def task_run_readings(api: collect.Api, contributions: dict[str, dict], runs: list[dict] | None,
                      uncollected: dict[str, str] | None = None,
                      processed: frozenset[str] = frozenset(),
                      ) -> dict[str, dict]:
    """``task id -> {"result", "failure"}`` for the completed run of every
    launched task a record holds (``task_run_recovery`` decides from it).
    ``result`` is ``collect.worker_run_result`` of the run; ``uncollected``
    (``uncollected_runs``) marks the artifact of an ended run that no tick
    can collect (``never_collected``: ``rejected`` or ``ambiguous``), and
    ``processed`` the runs whose artifact
    an earlier tick folded. ``failure`` is the reading of
    ``collect.agent_run_failure`` when the run failed before its agent for a
    failure of the pipeline, failed with no request answered by the model
    provider, ended without a Result when the provider refused a request,
    or never started a job: ``{"run_id",
    "pipeline", "job", "step", "version", "ended_at", "count"}``, where
    ``version`` is the pipeline code of the commit the run ran; ``None``
    otherwise. A failed read of one run is printed and leaves its task
    without a reading; the others are still read."""
    readings: dict[str, dict] = {}
    for c in contributions.values():
        aw = c.get("active_task")
        if not isinstance(aw, dict) or not isinstance(aw.get("dedupe_key"), str) \
                or not aw.get("launched_at") or runs is None:
            continue
        run = task_run_of(aw["dedupe_key"], runs)
        if run is None or run.get("status") != "completed" or aw["dedupe_key"] in readings:
            continue
        run_id = run["id"]
        try:
            result = collect.worker_run_result(api, run_id)
            if result.get("status") == "completed" and result.get("publication"):
                reason = (uncollected or {}).get(str(run_id))
                if str(run_id) in processed:
                    # Its artifact was folded, or recorded as a late effect,
                    # by an earlier tick, and the task is still held: a
                    # Result was collected and left it requested.
                    result["processed"] = True
                elif reason in ("rejected", "ambiguous"):
                    result["never_collected"] = reason
            failure = None
            if run.get("conclusion") not in pipeline_failure.NOT_ENDED_BADLY:
                found = collect.agent_run_failure(api, run_id)
                if found is not None:
                    failure = {"run_id": str(run_id), "pipeline": True, "job": found["job"],
                               "step": found["step"], "ended_at": found.get("ended_at"),
                               "version": collect.pipeline_version_at(api, found["head_sha"]),
                               "count": 1}
            readings[aw["dedupe_key"]] = {"result": result, "failure": failure}
        except (collect.CollectError, OSError) as error:
            print(f"run {run_id} of the task {aw['dedupe_key']} not read this tick: {error}",
                  file=sys.stderr)
    return readings


def _committed_history(aw: dict, evidence: dict[str, dict] | None) -> dict | bool | None:
    """The committed ``work_history`` evidence of the requested task ``aw``,
    ``False`` when its history or its task file (``task_build``) is not
    committed yet, ``None`` when it names no task id or ``evidence`` is not
    known."""
    if evidence is None or not aw.get("dedupe_key"):
        return None
    if task_build.evidence_id(aw["dedupe_key"]) not in evidence:
        return False
    return evidence.get(task_history.evidence_id(aw["dedupe_key"])) or False


def _terminal_task(c: dict, aw: dict, run_state: str, *, now: datetime,
                   policy: dict, details: dict | None = None
                   ) -> tuple[dict | None, dict | None, str]:
    """The table's row for a requested task whose run ended, or never
    started, without a usable Result (``decide.terminal_task``);
    ``details`` say why."""
    return decide.terminal_task(c, aw, run_state, now=now, policy=policy, details=details)


def _may_hold_task(rec: dict) -> bool:
    """Whether the record is in a state that can request a task at all: a
    working phase, or the submission rewrite of the handoff phase, and not
    paused."""
    return (rec["phase"] in TASK_PHASES or holds_rewrite_task(rec)) \
        and not rec.get("paused")


def _holds_task(rec: dict) -> bool:
    """Whether the record holds a requested task whose run may be launched:
    in a working phase, or at the rewrite step of the handoff phase."""
    return rec.get("active_task") is not None and (
        rec["phase"] != "handoff" or holds_rewrite_task(rec))


# The phase in which the table requests a task of each task.
TASK_PHASE = {"planning": "planning", "development_patch": "development",
              "development_repair": "development",
              "upstream_revision": "upstream_review",
              tasks.SUBMISSION_REWRITE: "handoff"}
# The state of the handoff phase that holds a requested task: the rewrite of
# the submission, at the first step of `handoff.preparing`.
SUBMISSION_REWRITE_STATE = lifecycle.SUBMISSION_REWRITE


def holds_rewrite_task(rec: dict) -> bool:
    """Whether the record is at the step of the handoff phase that can
    request a task: the rewrite of `handoff.preparing`, before one is
    accepted."""
    return lifecycle.in_submission_step(rec, lifecycle.STEP_REWRITE)


# The phases whose states can request a task outside the handoff phase.
TASK_PHASES = frozenset({"planning", "development", "upstream_review"})


def result_mismatch(rec: dict, pub: dict) -> str | None:
    """Why a Result does not match what the record requests, or ``None``.

    A Result is folded only when it matches the task identity: the current
    generation and revision of the record, and the requested task, which is
    the task the record holds (its task id). Everything else takes
    ``record_late_effect``. Park, abandon, and pause clear the task, so a
    matching revision alone does not prove a match.
    """
    if rec["phase"] == "handoff" and not holds_rewrite_task(rec):
        return "late Result during handoff"
    if not _may_hold_task(rec):
        return "late Result for a stopped contribution"
    if engine.waits_for_human(rec):
        # A wait for a human has no Result row; only its own rows leave it.
        return "late Result while the contribution waits for a human"
    state = engine.state_key(rec)
    if state in lifecycle.LIFECYCLE and not any(
            edge.transition.trigger == lifecycle.Trigger.RESULT
            and edge.verb != "record_late_effect" for edge in lifecycle.state_edges(state)):
        # Only the `agent_running` states fold a Result; a task that a record
        # holds in another state has none of their rows.
        return f"late Result: {state} has no row that folds a Result"
    task = pub.get("task") or {}
    generation, key = tasks.task_identity(task)
    if generation is None:
        return "late Result: its task names no task identity"
    current = int(rec.get("generation", 0))
    if generation != current:
        return f"late Result of generation {generation}, current is {current}"
    revision = task.get("revision")
    if revision != rec["revision"]:
        return f"late Result of revision {revision}, current is {rec['revision']}"
    if (pub.get("status") == "planning") != (rec["phase"] == "planning"):
        # A plan answers a planning task only, and a planning task
        # is answered by a plan only.
        return f"late Result: a {pub.get('status')} Result has no row in the {rec['phase']} phase"
    if pub.get("status") == submission.REWRITE and rec["phase"] != "handoff":
        return f"late Result: a submission rewrite has no row in the {rec['phase']} phase"
    requested = rec.get("active_task")
    if requested and TASK_PHASE.get(requested.get("task")) != rec["phase"]:
        # Each phase requests its own task only: a Result of a task of another
        # phase has no row of this one.
        return (f"late Result: the {requested.get('task')} task is not requested in the "
                f"{rec['phase']} phase")
    if requested and requested.get("generation") == current \
            and requested.get("revision") == revision \
            and requested.get("dedupe_key") == key \
            and task.get("task", requested.get("task")) == requested.get("task") \
            and (pub.get("status") == "planning") == (requested.get("task") == "planning"):
        # The task id names the task; a plan answers a planning task
        # only, and a planning task is answered by a plan only.
        return None
    return "late Result without matching a requested task"


def _late_effect(rec: dict, pub: dict, why: str, *, policy: dict, now: str,
                 extra: dict | None = None) -> dict:
    """The audit event of ``record_late_effect`` for one Result."""
    task = pub.get("task") or {}
    generation, key = tasks.task_identity(task)
    return engine.record_late_effect(
        rec, policy=policy, now=now, cause_id=_result_cause(pub, pub.get("worker_run_id")),
        details={"result_status": pub.get("status"), "task_revision": task.get("revision"),
                 "task_generation": generation, "task_work": key, "why": why,
                 **(extra or {})})


class ResultDeferred(Exception):
    """The pushed Result of a patch whose development PR is not open yet is
    not folded in this tick: ``development.waiting_ci`` requires the PR,
    which the controller opens from ``development.agent_running`` for the
    pushed ``head`` the tick read on the branch. The Result is read again
    until the PR is recorded; ``staged`` holds what the fold staged before
    it stopped."""

    def __init__(self, reason: str, staged: list[tuple[str, dict]], head: str | None = None):
        super().__init__(reason)
        self.reason = reason
        self.staged = staged
        self.head = head


def late_fold(rec: dict, outcome: dict, refused: engine.Refused | engine.Refusals, *, now: str,
              policy: dict, worker_run_id: str | None,
              staged: list[tuple[str, dict]]) -> tuple[dict, list[tuple[str, dict]]]:
    """A Result whose row the record no longer admits (it is paused, in
    another state, or at another revision: ``engine.LateEffect``) is
    recorded for audit by ``record_late_effect`` and never folded."""
    event = _late_effect(rec, dict(outcome, worker_run_id=worker_run_id),
                         f"the row is refused: {refused.detail}"[:500], policy=policy, now=now)
    return rec, staged + [("contributions", rec), ("events", event)]


def late_report_evidence(rec: dict, pub: dict, *, now: str, policy: dict,
                         known: dict[str, dict], details: dict) -> list[tuple[str, dict]]:
    """The report of a Result that takes ``record_late_effect`` although its
    push landed or may have landed (a ``pushed`` Result): the head may be on
    the branch and CI run on it, so the report is stored as ``worker_report``
    evidence of the task it answers, with the head its push job read back
    (``head_after``; ``head_candidate`` when the controller read the branch
    at another head), and the next repair reads what was tried on that
    head. The report and the patch of a Result that pushed nothing are
    stored too (``report_evidence``). A report that cannot be stored is recorded as
    such in ``details`` and never stops the fold of the late Result, which
    changes nothing else; an id already in ``known`` is not stored again."""
    pub = pushed_outcome(pub)
    task = pub.get("task") or {}
    landed = ("record_pushed_revision" if task.get("task") == "upstream_revision"
              else "record_pushed_patch")
    run = str(pub.get("worker_run_id") or (pub.get("artifact") or {}).get("run_id") or "0")
    revision = task.get("revision")
    if not isinstance(revision, int) or isinstance(revision, bool):
        revision = None
    if pub.get("status") != "pushed" or (
            worker_report.head_after(pub, landed) is None
            and worker_report.head_candidate(pub, landed) is None):
        # Nothing of it is on the branch: the report and the patch of the
        # attempt are stored all the same, for the history of later tasks.
        return report_evidence(rec, pub, "record_late_effect", now=now, policy=policy, run=run,
                               details=details, revision=revision, known=known,
                               why="the Result was not folded: it arrived after the record "
                                   "had left its task")
    try:
        evidence = worker_report.evidence(rec, pub, verb="record_late_effect", now=now,
                                          policy=policy, run=run, head_verb=landed,
                                          revision=revision)
    except worker_report.ReportError as error:
        details["report"] = f"not stored: {isolation.clean_text(error)}"
        return []
    if evidence is None:
        details["report"] = "absent"
        return []
    details["report_evidence_id"] = evidence["evidence_id"]
    if evidence["evidence_id"] in known:
        return []
    return [("evidence", evidence)]


def _result_cause(outcome: dict, worker_run_id: str | None) -> str | None:
    run = worker_run_id or (outcome.get("artifact") or {}).get("run_id")
    return str(run) if run else None


# The decisions of a verified plan. A Result without a plan, or with a
# decision that is none of these, has no usable plan.
PLAN_DECISIONS = ("develop", "park", "close")
# The `terminal_reason` of a contribution closed by its plan is derived by
# `plan_gate.close_confirmation` from PyPI documents the reconciler reads
# itself, never taken from the plan. PyPI is the one registry a close is
# confirmed from: the recorded distributions may name packages of any
# registry, so each PyPI project must also name the upstream repository.
_DISTRIBUTION_NAME = re.compile(r"[A-Za-z0-9._-]+")


def _park_reason(decision: dict) -> str:
    """The first of the short reasons a plan writes for its decision: the
    status comment shows it whole. A plan from before them has none."""
    why = decision.get("why")
    return " ".join(str(why[0]).split()) if isinstance(why, list) and why else ""


def _reject_plan(rec: dict, outcome: dict, *, now: str, policy: dict,
                    worker_run_id: str | None, evidence: dict | None,
                    why: str) -> tuple[dict, list[tuple[str, dict]]]:
    """Take ``reject_plan``, which counts the run in ``failed_tasks``, for
    a planning run Result without a usable plan: no plan, an invalid one (an incomplete
    patch scope included), a decision that is none of develop, park, and
    close, or a decision close that PyPI does not confirm."""
    staged: list[tuple[str, dict]] = [("evidence", evidence)] if evidence else []
    facts = {"plan_rejected"}
    details = {"result_status": outcome.get("status"),
               "decision": ((outcome.get("plan") or {}).get("proposal") or {}).get("decision")
               if isinstance(outcome.get("plan"), dict) else None,
               "why": why[:500],
               **({"evidence_id": evidence["evidence_id"]} if evidence else {})}
    # Why the plan was rejected, for the planner of the next attempt: the
    # history of its task carries it beside the rejected plan.
    staged.extend(report_evidence(
        rec, outcome, "reject_plan", now=now, policy=policy,
        run=str(worker_run_id or (outcome.get("artifact") or {}).get("run_id") or "0"),
        details=details, why=why,
        extra={"plan_evidence_id": evidence["evidence_id"] if evidence else None}))
    cause = _result_cause(outcome, worker_run_id)
    match engine.dispatch(engine.try_apply_transition(
            rec, "reject_plan", policy=policy, now=now, cause_id=cause, facts=facts,
            details=details), ("tick", "_reject_plan")):
        case engine.Applied() as out:
            pass
        case engine.LateEffect(refused):
            return late_fold(rec, outcome, refused, now=now, policy=policy,
                             worker_run_id=worker_run_id, staged=staged)
        case engine.Bug(refused):
            raise engine.TransitionRefused(refused, ("tick", "_reject_plan"))
    staged.extend([("events", out.event), ("contributions", out.record)])
    return out.record, staged


def _admitted_scope(rec: dict, decision: dict) -> tuple[str | None, list | None]:
    """The admission class and scope paths a plan decision admits: the
    plan's own for a decision develop, the recorded ``admission_override``
    for a decision park (the override applies against a park only)."""
    if decision.get("decision") == "park":
        override = rec.get("admission_override") or {}
        return override.get("class"), override.get("paths")
    return decision.get("admission_class"), decision.get("allowed_paths")


def fold_plan(rec: dict, outcome: dict, *, now: str, policy: dict,
              worker_run_id: str | None, pypi=None,
              committed: dict[str, dict] | None = None) -> tuple[dict, list[tuple[str, dict]]]:
    """Fold a planning run Result through the table's rows of
    ``planning.agent_running``.

    * no plan, a decision that is none of develop, park, and close, a
      patch scope that is incomplete where ``admit_development`` checks
      it, or a decision close that PyPI does
      not confirm: ``reject_plan``, which counts the run in
      ``failed_tasks`` (the tick takes ``exhaust_failed_tasks`` from
      ``planning.idle`` once it is exhausted);
    * develop, or park with a recorded ``admission_override``:
      ``admit_development`` to ``development.fix_needed``, on the fork the
      record names since ``provision_fork`` (for a refreshed plan, with the
      head and the development PR it recorded). It clears the override;
    * park without an override: ``park_planning``;
    * close, confirmed from PyPI: ``close_planning``. ``pypi`` reads
      the PyPI document of each recorded distribution
      (``collect.pypi_project`` by default), and each must name the
      record's upstream repository; ``terminal_reason`` is
      ``already_released`` when the latest release of a distribution has a
      riscv64 wheel, else ``no_work`` (pure-Python wheels only). A failed
      read raises ``collect.CollectError``: a collector failure, so the tick
      skips the contribution and folds the same Result again. A recorded
      override is not applied, and the event says so.

    The plan is recorded as evidence first. The rows set the plan, the
    admission class, the scope paths, and whether the coverage was complete
    for the admitted scope. ``admit_development`` also sets the pending
    feedback: the ``series_requirements`` evidence among it (looked up in
    ``committed``, the committed evidence by id) was measured against the
    plan this one replaces, so it is dropped, and the event names it; the
    observation measures the head against the admitted plan when CI passes.
    Every other pending feedback is kept.
    """
    if engine.state_key(rec) != "planning.agent_running":
        raise lifecycle.TransitionError(
            f"a planning run Result is folded in planning.agent_running only, not in "
            f"{engine.state_key(rec)}")
    plan = outcome.get("plan")
    staged: list[tuple[str, dict]] = []
    evidence = None
    if isinstance(plan, dict):
        eid = safe_id(f"plan-{rec['contribution_id'].replace('/', '--')}-r{rec['revision']}")
        evidence = {"schema_version": 1, "evidence_id": eid, "contribution_id": rec["contribution_id"],
                    "kind": "plan", "policy_version": policy.get("policy_version", "unknown"),
                    "collected_at": now,
                    "summary": str((outcome.get("proposal") or {}).get("diagnosis")
                                   or "planning plan")[:8000],
                    "limitations": [], "data": plan,
                    "digests": {"artifact": (outcome.get("artifact") or {}).get("digest") or ""}}
    decision = (plan.get("proposal") if isinstance(plan, dict) else None)
    decision = decision if isinstance(decision, dict) else {}
    kind = decision.get("decision")
    common = dict(policy=policy, now=now, worker_run_id=worker_run_id, evidence=evidence)
    if evidence is None:
        return _reject_plan(rec, outcome, why="the Result has no plan", **common)
    if kind not in PLAN_DECISIONS:
        return _reject_plan(rec, outcome, why=f"the plan decision {kind!r} is not develop, "
                               "park, or close", **common)
    close_reason = close_finding = None
    if kind == "close":
        # `closed.idle` is final and the plan is worker output: PyPI, read
        # here, confirms the close and gives its reason.
        read = pypi or collect.pypi_project
        names = [n for n in (rec.get("distributions") or []) if isinstance(n, str)]
        documents = {name: read(name) if _DISTRIBUTION_NAME.fullmatch(name) else None
                     for name in names}
        close_reason, problem, close_finding = plan_gate.close_confirmation(
            names, documents, upstream=(rec.get("upstream") or {}).get("full_name"))
        if problem:
            return _reject_plan(
                rec, outcome, why=f"PyPI does not confirm the decision close: {problem}",
                **common)
    staged.append(("evidence", evidence))
    cause = _result_cause(outcome, worker_run_id)
    override = rec.get("admission_override")
    rationale = str(decision.get("rationale") or "")[:2000]
    details = {"decision": kind, "evidence_id": evidence["evidence_id"]}
    if kind == "close":
        if override:
            details["admission_override_not_applied"] = override
        outcome_row = engine.try_apply_transition(
            rec, "close_planning", policy=policy, now=now, cause_id=cause,
            facts={"plan_decision_close", "close_confirmed_by_pypi"},
            values={"terminal_reason": close_reason},
            details=details | {"rationale": rationale, "pypi": close_finding})
    elif kind == "park" and not override:
        outcome_row = engine.try_apply_transition(
            rec, "park_planning", policy=policy, now=now, cause_id=cause,
            facts={"plan_decision_park"},
            values={"parked_reason": _park_reason(decision) or rationale or "the plan decided park"},
            details=details)
    else:
        admission_class, paths = _admitted_scope(rec, decision)
        # The scope is a guard of the admission: a refreshed plan whose
        # scope is incomplete is rejected as a first plan is, so no patch
        # task is requested without a checked scope. An override is
        # checked too, since nothing else names its
        # class and paths; its paths are the human's scope, so the plan's
        # coverage is recorded for it but does not refuse it.
        problem = plan_gate.scope_problem(decision, admission_class=admission_class,
                                             allowed_paths=paths)
        refused = (plan_gate.scope_problem(decision, admission_class=admission_class,
                                              allowed_paths=paths, coverage=False)
                   if kind == "park" else problem)
        if refused:
            return _reject_plan(
                rec, outcome, why=f"the admitted patch scope is incomplete: {refused}",
                **common)
        if override and kind == "park":
            details["admission_override"] = override
        elif override:
            details["admission_override_cleared"] = override
        pending = list(rec.get("pending_feedback_evidence_ids") or [])
        superseded = [i for i in pending if ((committed or {}).get(i) or {}).get("kind")
                      == "series_requirements"]
        if superseded:
            details["superseded_series_requirements"] = superseded[:8]
        values = {"plan_evidence_id": evidence["evidence_id"],
                  "admission_class": admission_class,
                  "scope_paths": list(paths) if isinstance(paths, list) else paths,
                  "scope_coverage_complete": problem is None,
                  "pending_feedback_evidence_ids": [i for i in pending if i not in superseded]}
        outcome_row = engine.try_apply_transition(
            rec, "admit_development", policy=policy, now=now, cause_id=cause,
            facts={"development_admitted", "patch_scope_complete"},
            values=values, details=details)
    match engine.dispatch(outcome_row, ("tick", "fold_plan")):
        case engine.Applied() as out:
            new = out.record
            staged.extend([("events", out.event), ("contributions", new)])
            return new, staged
        case engine.LateEffect(refused):
            return late_fold(rec, outcome, refused, now=now, policy=policy,
                             worker_run_id=worker_run_id, staged=staged)
        case engine.Bug(refused):
            raise engine.TransitionRefused(refused, ("tick", "fold_plan"))


_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def _outcome_basis_problem(rec: dict, outcome: dict, worker_run_id: str | None) -> str | None:
    approval = rec.get("handoff_approval") or {}
    if outcome.get("verdict") not in (submission.PASS, submission.FAIL):
        return "the outcome has no verdict"
    if outcome.get("approved_head") != approval.get("head") \
            or outcome.get("base_sha") != rec["upstream"].get("base_sha"):
        return "the outcome is not for the approved head on the frozen base"
    reasons = outcome.get("reasons")
    if not isinstance(reasons, list) or not all(isinstance(r, str) for r in reasons) \
            or len(reasons) > submission.MAX_REASONS:
        return "the outcome's reasons are malformed"
    if outcome["verdict"] == submission.FAIL and not reasons:
        return "a failed outcome names no reason"
    if not re.fullmatch(r"[1-9][0-9]{0,19}", str(worker_run_id or "")):
        return "the outcome names no worker run"
    artifact = outcome.get("publication_artifact_id")
    if not isinstance(artifact, int) or isinstance(artifact, bool) or artifact <= 0:
        return "the outcome names no publication artifact"
    return None


def _rewrite_problem(rec: dict, outcome: dict, worker_run_id: str | None) -> str | None:
    """Why the trusted outcome of a submission rewrite is unusable, or ``None``."""
    problem = _outcome_basis_problem(rec, outcome, worker_run_id)
    if problem or outcome["verdict"] == submission.FAIL:
        return problem
    commits = outcome.get("commits")
    if outcome["reasons"] or not isinstance(commits, list) or not commits \
            or len(commits) > handoff.MAX_COMMITS \
            or not all(isinstance(c, dict) and isinstance(c.get("message"), str)
                       and len(c["message"]) <= 20000 and _SHA_RE.match(str(c.get("tree")))
                       for c in commits) \
            or not all(_SHA_RE.match(str(outcome.get(k) or "")) for k in
                       ("head", "clean_tree", "candidate_tree")) \
            or commits[-1]["tree"] != outcome["clean_tree"] \
            or not all(re.fullmatch(r"[0-9a-f]{64}", str(outcome.get(k) or ""))
                       for k in ("series_digest", "text_digest")) \
            or not isinstance(outcome.get("title"), str) or not outcome["title"].strip() \
            or len(outcome["title"]) > submission.MAX_TITLE \
            or not isinstance(outcome.get("body"), str) or len(outcome["body"]) > submission.MAX_BODY \
            or submission.text_digest(outcome["title"], outcome["body"]) != outcome["text_digest"]:
        return "a passing outcome is malformed"
    return None


_UNREVIEWED_WHY = {"unreviewed": "the Result was not independently reviewed: its review loop is "
                                 "missing, or no reviewer launch bears it out"}
REVIEW_FREE_MAX = len(PIPELINE_RELEASE_BACKOFF)


def _unreviewed_details(aw: dict, why: str) -> dict:
    """The details of the terminal task of a Result that no review covers
    (``unreviewed``, ``verified``): a failure of the pipeline, so the next
    graph is allocated with nothing charged
    (``reallocate_after_pipeline_failure``). The free relaunches are counted on
    the task in its own field (``review_free``, apart from ``pipeline_free``,
    which the version gate of the failures before the agent resets) and are at
    most ``REVIEW_FREE_MAX`` before each charged retry: the next Result with no
    review is a task without a usable Result, charged by ``allocate_task_retry``
    (which, within ``failed_tasks``, starts the count again)."""
    used = int(aw.get("review_free") or 0)
    if used >= REVIEW_FREE_MAX:
        return {"why": f"{why}; its {REVIEW_FREE_MAX} free relaunches are spent"}
    return {"pipeline_failure": {"version": "review-loop", "free_count": 0,
                                 "review_free": used + 1}, "why": why}


def _unusable_submission_result(rec: dict, why: str, *, now: str, policy: dict,
                                outcome: dict | None = None, run: str | None = None
                                ) -> tuple[dict, list[tuple[str, dict]]]:
    """A rewrite Result that is not usable: a task without a usable
    Result (``allocate_task_retry``, then ``exhaust_failed_tasks``). Its report
    is stored for the history of the next task."""
    aw = rec.get("active_task") or {}
    extra: dict[str, Any] = {}
    reports = unusable_report(rec, outcome, why, now=now, policy=policy, run=run,
                              details=extra)
    new, event, decision = _terminal_task(rec, aw, "result_unusable",
                                          now=datetime.fromisoformat(now), policy=policy)
    if new is None:
        raise lifecycle.TransitionError(f"an unusable submission Result: {decision}")
    event = dict(event, details=dict(event.get("details") or {}, **extra,
                                     why=isolation.clean_text(why, 300)))
    return new, [*reports, ("contributions", new), ("events", event)]


def _submission_evidence(rec: dict, kind: str, outcome: dict, data: dict, summary: str, *,
                         now: str, policy: dict, worker_run_id: str | None) -> dict:
    run = str(worker_run_id or "0")
    eid = safe_id(f"{kind.replace('_', '-')}-{rec['contribution_id'].replace('/', '--')}"
                  f"-r{rec['revision']}-{run}")
    evidence = {"schema_version": 1, "evidence_id": eid, "contribution_id": rec["contribution_id"],
                "kind": kind, "policy_version": policy.get("policy_version", "unknown"),
                "collected_at": now, "summary": summary[:8000], "limitations": [], "data": data,
                "digests": {"series": str(outcome.get("series_digest") or "")}}
    schemas.validate("evidence", evidence)
    return evidence


def fold_submission_rewrite(rec: dict, outcome: dict, *, now: str, policy: dict,
                            worker_run_id: str | None) -> tuple[dict, list[tuple[str, dict]]]:
    """Fold the Result of the submission rewrite task through the table's
    rows of ``handoff.preparing``.

    The worker run's push job ran the trusted deterministic check
    (``submission.check_rewrite``) without a token: its outcome is the
    verdict, which includes the review loop the worker ran on its series. A
    pass takes ``accept_submission_rewrite`` with the rewritten series,
    title, and description recorded as rewrite evidence, which the build of
    the upstream branch writes. A fail takes
    ``reject_submission_rewrite``: the reasons are recorded and become the
    pending feedback of the next development task; nothing is posted. An
    outcome that is not usable is a task without a usable Result."""
    if outcome.get("status") == "unreviewed":
        # The trusted check found no review of the rewrite (the reviewers could
        # not run, or the worker reviewed its own series): a failure of the
        # pipeline, relaunched with nothing charged.
        new, event, decision = _terminal_task(
            rec, rec.get("active_task") or {}, "result_unusable",
            now=datetime.fromisoformat(now), policy=policy,
            details=_unreviewed_details(rec.get("active_task") or {},
                                        "the rewrite was not independently reviewed"))
        if new is None:
            raise lifecycle.TransitionError(f"an unreviewed rewrite Result: {decision}")
        reports = unusable_report(rec, outcome, "the rewrite was not independently reviewed",
                                  now=now, policy=policy, run=worker_run_id, details={})
        return new, [*reports, ("contributions", new), ("events", event)]
    why = (_rewrite_problem(rec, outcome, worker_run_id)
           if outcome.get("status") == submission.REWRITE
           else f"the rewrite Result is not usable: {outcome.get('status')}: "
                f"{outcome.get('reason') or ''}")
    if why:
        return _unusable_submission_result(rec, why, now=now, policy=policy, outcome=outcome,
                                           run=worker_run_id)
    if outcome["verdict"] == submission.PASS and not (
            isinstance(outcome.get("review_loop_rounds"), int)
            and not isinstance(outcome["review_loop_rounds"], bool)
            and outcome["review_loop_rounds"] >= 1):
        # A pass checked by a pipeline that had no review loop (the worker run
        # began before the deploy): the rewrite was never reviewed, and it is
        # not accepted. It is a task without a usable Result of the pipeline
        # that dispatched it, relaunched with nothing charged.
        new, event, decision = _terminal_task(
            rec, rec.get("active_task") or {}, "result_unusable",
            now=datetime.fromisoformat(now), policy=policy,
            details=_unreviewed_details(rec.get("active_task") or {},
                                        "the rewrite passed a check that read no review loop"))
        if new is None:
            raise lifecycle.TransitionError(f"a rewrite Result of the retired review: {decision}")
        reports = unusable_report(rec, outcome, "the rewrite passed a check that read no "
                                  "review loop", now=now, policy=policy, run=worker_run_id,
                                  details={})
        return new, [*reports, ("contributions", new), ("events", event)]
    passed = outcome["verdict"] == submission.PASS
    data = {"verdict": outcome["verdict"], "reasons": list(outcome["reasons"]),
            "approved_head": outcome["approved_head"], "base_sha": outcome["base_sha"],
            "artifact": {"run_id": str(worker_run_id),
                         "artifact_id": outcome.get("publication_artifact_id"),
                         "expires_at": outcome.get("publication_artifact_expires_at")}}
    if passed:
        data.update({k: outcome[k] for k in ("title", "body", "head", "clean_tree",
                                             "candidate_tree", "series_digest", "text_digest")},
                    commits=[{"message": c["message"], "tree": c["tree"]}
                             for c in outcome["commits"]],
                    rules_from=[str(n)[:200] for n in outcome.get("rules_from") or []][:4])
    summary = ("The submission rewrite passed the trusted check." if passed else
               "The submission rewrite did not pass:\n"
               + "\n".join(f"- {r}" for r in data["reasons"]))
    evidence = _submission_evidence(rec, submission.REWRITE, outcome, data, summary, now=now,
                                    policy=policy, worker_run_id=worker_run_id)
    eid = evidence["evidence_id"]
    cause = _result_cause(outcome, worker_run_id)
    details = {"evidence_id": eid, "verdict": outcome["verdict"],
               "reasons": [isolation.clean_text(r, 300) for r in data["reasons"][:8]]}
    reports: list[tuple[str, dict]] = []
    if passed:
        details = dict(details, head=outcome["head"])
        reports = report_evidence(rec, outcome, "accept_submission_rewrite", now=now,
                                  policy=policy, run=worker_run_id, details=details)
        outcome_row = engine.try_apply_transition(
            rec, "accept_submission_rewrite", policy=policy, now=now, cause_id=cause,
            facts={"submission_rewrite_passed"}, values={"submission_rewrite_id": eid},
            details=details)
    else:
        reports = report_evidence(rec, outcome, "reject_submission_rewrite", now=now,
                                  policy=policy, run=worker_run_id, details=details,
                                  why="the submission rewrite did not pass: "
                                      + "; ".join(str(r) for r in data["reasons"][:8]),
                                  extra={"submission_evidence_id": eid})
        pending = list(dict.fromkeys((rec.get("pending_feedback_evidence_ids") or []) + [eid]))
        outcome_row = engine.try_apply_transition(
            rec, "reject_submission_rewrite", policy=policy, now=now, cause_id=cause,
            facts={"submission_rewrite_failed"},
            values={"pending_feedback_evidence_ids": pending[-64:]}, details=details)
    match engine.dispatch(outcome_row, ("tick", "fold_submission_rewrite")):
        case engine.Applied() as out:
            pass
        case engine.LateEffect(refused):
            return late_fold(rec, outcome, refused, now=now, policy=policy,
                             worker_run_id=worker_run_id, staged=[])
        case engine.Bug(refused):
            raise engine.TransitionRefused(refused, ("tick", "fold_submission_rewrite"))
    return out.record, [("evidence", evidence), *reports, ("events", out.event),
                        ("contributions", out.record)]


def apply_publication(rec: dict, outcome: dict, *, now: str, policy: dict | None = None,
                      worker_run_id: str | None = None, evidence: dict | None = None,
                      pypi=None) -> tuple[dict, list[tuple[str, dict]]]:
    """Fold one Result (the outcome of the worker run's push job, or of the
    planner) into the record.

    * A planning task: the plan decides, by the table (``fold_plan``);
    * the submission rewrite task: its trusted check decides
      (``fold_submission_rewrite``);
    * A patch task in development and a revision task in upstream review: the
      table's rows (``fold_patch_result``).

    ``pypi`` reads a PyPI document for the confirmation of a decision close
    (``collect.pypi_project`` by default).
    """
    if outcome.get("status") == "planning":
        return fold_plan(rec, outcome, now=now, policy=policy or {},
                         worker_run_id=worker_run_id, pypi=pypi, committed=evidence)
    if engine.state_key(rec) == SUBMISSION_REWRITE_STATE:
        return fold_submission_rewrite(rec, outcome, now=now, policy=policy or {},
                                       worker_run_id=worker_run_id)
    return fold_patch_result(rec, outcome, now=now, policy=policy or {},
                             worker_run_id=worker_run_id, evidence=evidence)


_ARTIFACT_KEYS = ("artifact_id", "name", "digest", "run_id")

# The rows that fold a Result the pipeline acts on: an accepted Result, or
# a pushed head a check rejected. The report of an accepted Result is
# required: a task that carries a history never drops it. The report of
# every other fold (a pushed head a check rejected, a rejected, stale or
# blocked proposal, a question, a Result that is not usable) is stored too, with the reason the
# Result was not accepted, and never keeps its row from being taken. Every
# later task of the contribution carries them all in its history.
REPORT_VERBS = frozenset({"record_pushed_patch", "record_pushed_revision",
                          "reject_pushed_patch", "reject_pushed_revision",
                          "accept_submission_rewrite",
                          "request_ci_rerun", "require_reviewer_answer",
                          "answer_feedback"})


def report_evidence(rec: dict, outcome: dict, verb: str, *, now: str, policy: dict,
                    run: str | None, details: dict,
                    revision: int | None = None, why: str | None = None,
                    extra: dict | None = None,
                    known: dict[str, dict] | None = None) -> list[tuple[str, dict]]:
    """The report of a Result folded by ``verb``, staged as ``worker_report``
    evidence with the patch of the attempt (``worker_report.patch``); its id
    is named in ``details``, or that it is absent when the task carries no
    history and returned no usable report.

    A success row (``REPORT_VERBS`` but the rows of a rejected pushed head)
    of a task that carries a history never drops its report:
    ``worker_report.evidence`` raises when it cannot be stored, so the
    contribution pauses and the Result stays unfolded.

    Every other row never fails over the report: nothing accepted it, so the
    report may be the very thing that is missing or invalid. Its evidence is
    stored whatever the report is, with the stage and reason the Result was
    not accepted (the failed check of a pushed head, else ``why`` or the
    reason of the Result), which the history of the next task carries; a
    report that cannot be used is replaced there by a line that says so, and
    one that cannot be stored at all is named in ``details`` while the row
    is still taken.

    ``revision`` is the revision of the task when the record has left it,
    ``extra`` names other evidence of the same Result, and an id already in
    ``known`` is not stored again."""
    if verb in REPORT_VERBS and verb not in lifecycle.PUSHED_REJECTED_VERBS:
        evidence = worker_report.evidence(rec, outcome, verb=verb, now=now, policy=policy,
                                          run=str(run or "0"), revision=revision, extra=extra)
    else:
        check = outcome.get("check") if isinstance(outcome.get("check"), dict) else {}
        stage = details.get("check_stage") or str(
            outcome.get("failure_class") or outcome.get("status") or "result")
        reason = check.get("reason") or details.get("check_reason") or why \
            or outcome.get("reason") or f"the Result was folded by {verb}"
        try:
            evidence = worker_report.evidence(
                rec, outcome, verb=verb, now=now, policy=policy, run=str(run or "0"),
                revision=revision, required=False, extra=extra,
                failed_check={"stage": stage, "reason": reason})
        except worker_report.ReportError as error:
            details["report"] = f"not stored: {isolation.clean_text(error)}"
            return []
    if evidence is None:
        details["report"] = "absent"
        return []
    details["report_evidence_id"] = evidence["evidence_id"]
    if known is not None and evidence["evidence_id"] in known:
        return []
    return [("evidence", evidence)]


def _rehearsal_evidence(rec: dict, outcome: dict, run: str, policy: dict, now: str) -> dict:
    """The evidence a worker reports when its reproduction infrastructure
    was blocked."""
    proposal = outcome.get("proposal") or {}
    evidence = {
        "schema_version": 1,
        "evidence_id": safe_id(
            f"rehearsal-{rec['contribution_id'].replace('/', '--')}-r{rec['revision']}-{run}"),
        "contribution_id": rec["contribution_id"],
        "kind": "rehearsal",
        "policy_version": policy.get("policy_version", "unknown"),
        "collected_at": now,
        "summary": str(outcome.get("reason") or "worker reproduction infrastructure blocked")[:8000],
        "limitations": list(proposal.get("validation_not_performed") or [])[:16],
        "data": {
            "worker_run_id": run,
            "failure_class": outcome.get("failure_class"),
            "failure_cluster": proposal.get("failure_cluster"),
            "reproduction": proposal.get("reproduction"),
        },
        "digests": {"artifact": (outcome.get("artifact") or {}).get("digest") or ""},
    }
    schemas.validate("evidence", evidence)
    return evidence


# The states whose Results ``fold_patch_result`` folds, and the rows that
# differ between them: the row that accepts a pushed head, the row that
# records a pushed head that failed a check made after the push, what a
# `no_change` report and a branch that moved away take.
# The result artifacts a record remembers as folded: the controller lists the
# 100 newest runs of each of two workflows (planner, worker) and downloads
# again only the artifacts no record holds; the fence of one record keeps more
# than twice as many as a listing holds.
PROCESSED_RESULTS = 256
TASK_RESULT_STATES = {
    "development.agent_running": {"pushed": "record_pushed_patch",
                                  "pushed_rejected": "reject_pushed_patch",
                                  "stale": "discard_stale_patch",
                                  "clarify": "require_clarification",
                                  "answered": "answer_feedback"},
    "upstream_review.agent_running": {"pushed": "record_pushed_revision",
                                      "pushed_rejected": "reject_pushed_revision",
                                      "moved": "replan_revision",
                                      "no_change": "require_reviewer_answer",
                                      "clarify": "require_clarification"},
}

_SHA = re.compile(r"[0-9a-f]{40}")
# Outcomes of the worker runs that began before the worker run pushed its own
# patch: a confirmed publication of the separate job is a pushed head, which
# the branch read decides like any other; one that was not confirmed is a
# Result that left nothing usable.
_LEGACY_PUSHED = ("published",)
_LEGACY_UNUSABLE = ("uncertain", "infra_error")
# The outcome status of a worker run that pushed (a Result, not an operation).
_PUSHED_STATUS = {"status": "pushed"}


def pushed_outcome(outcome: dict) -> dict:
    """``outcome`` in the shape of the worker run's push job: a confirmed
    publication of an earlier pipeline becomes ``pushed`` at the head it
    read back, its checks passed."""
    if outcome.get("status") in _LEGACY_PUSHED and _SHA.fullmatch(str(outcome.get("candidate"))):
        changed = ((outcome.get("operation") or {}).get("proposed") or {}).get("changed_files")
        return dict(outcome, head=outcome["candidate"], check={"status": "accepted"},
                    changed_files=changed or [], **_PUSHED_STATUS)
    return outcome


def extended_scope(scope_paths: list[str] | None, changed_files: list[str] | None
                   ) -> tuple[list[str] | None, list[str], str | None]:
    """The admitted scope after an accepted pushed patch that changed
    ``changed_files``: (the scope, the paths that joined it, why an
    extension was not recorded). Only the files that no admitted path
    matches join it, as exact paths, once each and in order
    (``common.widen_scope``, with the matching rule of every scope check,
    ``common.scope_covers``). A record without an admitted scope keeps none:
    the payload then falls back to the contract, which a scope made only of
    the pushed files would narrow. An extension that would leave the scope
    invalid (more than ``common.SCOPE_PATHS_MAX`` paths, or an unsafe one)
    is not recorded and the scope is kept, with the reason; the check after
    the push validated it, so this is defensive, and the fold never fails
    over a patch that is already on the branch. Never raises."""
    if not scope_paths:
        return scope_paths, [], None
    changed = [path for path in changed_files or [] if isinstance(path, str)]
    try:
        widened = widen_scope(scope_paths, changed)
    except ValueError as error:
        added = [path for path in dict.fromkeys(changed) if not scope_covers(path, scope_paths)]
        return scope_paths, [], f"the pushed files {added} did not join the scope: {error}"
    return widened, widened[len(scope_paths):], None


# The tasks whose run pushes nothing to a branch of the fork.
NO_PUSH_TASKS = ("planning", tasks.SUBMISSION_REWRITE)


def reads_branch(pub: dict) -> bool:
    """Whether the tick reads the branch of the fork before it folds the
    Result ``pub``: a Result of a task that pushes which says it pushed, says
    its push failed, or says the branch moved. What the push job reports
    about the branch is never taken on its word."""
    if (pub.get("task") or {}).get("task") in NO_PUSH_TASKS:
        return False
    status = pub.get("status")
    return status in ("pushed", "push_failed") \
        or (status == "rejected" and pub.get("failure_class") == "stale")


def _unusable(rec: dict, why: str, *, now: str, policy: dict,
              details: dict | None = None, outcome: dict | None = None,
              run: str | None = None) -> tuple[dict, list[tuple[str, dict]]]:
    """A Result of a patch or revision task that left nothing usable: a push
    that did not land, a rerun that could not be requested, or the outcome of
    an earlier pipeline that never reached the branch. The task is
    without a usable Result (``allocate_task_retry``, then
    ``exhaust_failed_tasks``). The report and the patch of the attempt
    (``outcome``) are stored for the history of the next task."""
    aw = rec.get("active_task") or {}
    details = dict(details or {})
    reports = unusable_report(rec, outcome, why, now=now, policy=policy, run=run,
                              details=details)
    new, event, decision = _terminal_task(rec, aw, "result_unusable",
                                          now=datetime.fromisoformat(now), policy=policy,
                                          details=details)
    if new is None:
        raise lifecycle.TransitionError(f"an unusable patch Result: {decision}")
    event = dict(event, details=dict(event.get("details") or {},
                                     why=isolation.clean_text(why, 300)))
    return new, [*reports, ("contributions", new), ("events", event)]


def unusable_report(rec: dict, outcome: dict | None, why: str, *, now: str, policy: dict,
                    run: str | None, details: dict) -> list[tuple[str, dict]]:
    """The report and the patch of a Result that is not usable, staged for
    the history of the next task (``report_evidence`` of the row
    ``allocate_task_retry``, which never fails over the report)."""
    if not isinstance(outcome, dict):
        return []
    revision = (outcome.get("task") or {}).get("revision")
    if not isinstance(revision, int) or isinstance(revision, bool):
        revision = None
    return report_evidence(rec, outcome, "allocate_task_retry", now=now, policy=policy,
                           run=run or str((outcome.get("artifact") or {}).get("run_id") or "0"),
                           details=details, revision=revision, why=why)


def fold_patch_result(rec: dict, outcome: dict, *, now: str, policy: dict,
                      worker_run_id: str | None, evidence: dict[str, dict] | None = None
                      ) -> tuple[dict, list[tuple[str, dict]]]:
    """Fold the Result of a patch task through the rows of
    ``development.agent_running``, or of a revision task through the rows of
    ``upstream_review.agent_running``.

    The worker run pushed its own commits (``fork_push``); its outcome names
    the head it pushed, and the tick read the branch head
    (``outcome["branch_head"]``) before this fold. The branch decides, not
    what the push job reports about it:

    * ``pushed`` and the branch is at that head: the checks made after the
      push decide. Passed: ``record_pushed_patch`` (clears exactly the
      feedback the task carried; the pushed files that no admitted path
      matches join ``scope_paths`` beside the row; the task is counted in
      ``failed_tasks`` until tests pass on a head), or ``record_pushed_revision``, which also
      records the head in ``upstream_pr.head_sha``. Failed:
      ``reject_pushed_patch`` or ``reject_pushed_revision``, which record the
      head and return to ``fix_needed``; the report is kept for the repair,
      with the stage and reason of the check, and a report that is missing
      or invalid never keeps the row from being taken.
    * ``push_failed`` and the branch is at the head the Result names: the
      push landed and its checks did not run, so it is a pushed head that no
      check accepted (``reject_pushed_patch``, ``reject_pushed_revision``).
    * ``pushed`` or ``push_failed`` and the branch is still at the head the
      task started from (or was not read): the push did not land, and the
      task is without a usable Result (``allocate_task_retry``, then
      ``exhaust_failed_tasks``).
    * ``pushed`` or ``push_failed`` and the branch is elsewhere, or rejected
      as stale: the branch moved; ``discard_stale_patch`` in development,
      where the observation records the head. Upstream review observes no
      branch while a task is due or running, so a branch the controller
      reads at another head than the recorded one is recorded by
      ``replan_revision``, which charges nothing, and the next revision
      starts again from it; a stale Result whose branch is at the recorded
      head takes ``reject_patch_proposal``.
    * rejected in validation, blocked, or a ``proposal``:
      ``reject_patch_proposal``; a blocked Result's rehearsal evidence is
      recorded and named in the event.
    * a ``no_change`` report: ``request_ci_rerun`` in development when the
      task carries no feedback, ``test_reruns`` remains, and the outcome
      carries the receipt of the rerun the worker run requested
      (``ci_rerun.receipt_problem``; without it the Result is not usable),
      ``reject_patch_proposal`` otherwise; ``require_reviewer_answer`` in
      upstream review.
    * ``answered`` (every question the task carried is answered and nothing
      changed): ``answer_feedback`` in development.
    * ``needs_clarification``: ``require_clarification``.

    A refused row raises ``TransitionError``."""
    rows = TASK_RESULT_STATES.get(engine.state_key(rec))
    if rows is None:
        raise lifecycle.TransitionError(
            f"the Result of patch or revision task is folded in "
            f"{' or '.join(TASK_RESULT_STATES)} only, not in {engine.state_key(rec)}")
    outcome = pushed_outcome(outcome)
    status, fclass = outcome.get("status"), outcome.get("failure_class")
    run = str(worker_run_id or (outcome.get("artifact") or {}).get("run_id") or "0")
    cause = _result_cause(outcome, worker_run_id)
    # The revision of the task the Result answers.
    revision = (outcome.get("task") or {}).get("revision")
    if not isinstance(revision, int) or isinstance(revision, bool):
        revision = None
    details: dict[str, Any] = {"result_status": status}
    if fclass:
        details["failure_class"] = fclass
    if outcome.get("reason"):
        details["reason"] = str(outcome["reason"])[:500]
    if status in ("verified", "unreviewed"):
        # The Result of a worker run that began before the review loop, or
        # whose review the gate found missing before any push: a failure of
        # the pipeline, relaunched with nothing charged a bounded number of
        # times (``_unreviewed_details``).
        aw = rec.get("active_task") or {}
        new, event, decision = _terminal_task(
            rec, aw, "result_unusable", now=datetime.fromisoformat(now), policy=policy,
            details=_unreviewed_details(aw, _UNREVIEWED_WHY.get(
                status, "the Result is a patch held for a review that no longer exists")))
        if new is None:
            raise lifecycle.TransitionError(f"a Result of the retired review: {decision}")
        reports = unusable_report(rec, outcome, "the Result was not independently reviewed",
                                  now=now, policy=policy, run=run, details={})
        return new, [*reports, ("contributions", new), ("events", event)]
    observed = outcome.get("branch_head")
    if status == "push_failed" and _SHA.fullmatch(str(outcome.get("head"))) \
            and observed == outcome["head"]:
        # The push job reports a failed push (the push or its read-back
        # failed), and the controller finds the head on the branch: the push
        # landed. Its checks did not run, so it is a pushed head that no
        # check accepted, recorded so that the next task starts from it.
        outcome = dict(outcome, check={
            "status": "rejected", "stage": "check",
            "reason": "the checks after the push did not run: the push job reported "
                      f"{isolation.clean_text(outcome.get('reason') or 'a failed push', 300)}"},
            **_PUSHED_STATUS)
        status = "pushed"
    started = (outcome.get("task") or {}).get("expected_head")
    if status == "push_failed" and observed is not None \
            and _SHA.fullmatch(str(started)) and observed != started:
        # Neither the pushed head nor the head the task started from: the
        # branch moved, as for a stale Result.
        status, fclass = "rejected", "stale"
    if status in _LEGACY_UNUSABLE or status == "push_failed":
        return _unusable(rec, str(outcome.get("reason") or f"the Result is {status}"),
                         now=now, policy=policy, details=details, outcome=outcome, run=run)
    if status == "proposal":
        status, fclass = "rejected", "validation"
    staged: list[tuple[str, dict]] = []
    values: dict[str, Any] = {}
    stale = False
    if status == "pushed":
        head = outcome.get("head")
        started = (outcome.get("task") or {}).get("expected_head")
        if not (isinstance(head, str) and _SHA.fullmatch(head)):
            raise lifecycle.TransitionError("a pushed Result names no head")
        details.update(head=head, branch_head=observed)
        if observed == started or observed is None:
            return _unusable(rec, f"the push of {head} is not on the branch, which is at "
                                  f"{observed}", now=now, policy=policy, details=details,
                             outcome=outcome, run=run)
        if observed != head:
            stale = True
        else:
            check = outcome.get("check") or {}
            if check.get("status") == "accepted":
                verb = rows["pushed"]
                facts = {"patch_pushed" if verb == "record_pushed_patch" else "revision_pushed"}
            else:
                verb = rows["pushed_rejected"]
                facts = {"pushed_patch_rejected" if verb == "reject_pushed_patch"
                         else "pushed_revision_rejected"}
                details.update(check_stage=str(check.get("stage") or "check")[:64],
                               check_reason=str(check.get("reason") or "")[:500])
            values["fork.head_sha" if verb == "reject_pushed_patch" else "upstream_pr.head_sha"] = head
            if verb == "record_pushed_patch":
                values = {}
            details["previous_head"] = lifecycle.recorded_head(rec)
    if status == "rejected" and fclass == "stale":
        stale = True
    if stale and status in ("pushed", "rejected"):
        if "stale" in rows:
            verb, facts = rows["stale"], {"proposal_stale"}
        elif _SHA.fullmatch(str(observed)) and observed != lifecycle.recorded_head(rec):
            # Upstream review has no observation of a branch that moved while
            # a task was due or running, so the head is recorded here,
            # wherever it moved (ahead, rewritten, another line), and the
            # next revision starts again from it. Nothing is charged.
            verb, facts = rows["moved"], {"revision_branch_moved"}
            values = {"upstream_pr.head_sha": observed}
            details.update(head=observed, previous_head=lifecycle.recorded_head(rec))
        else:
            verb, facts = "reject_patch_proposal", {"proposal_rejected_or_blocked"}
    elif status == "pushed":
        pass
    elif status == "no_change" and "no_change" in rows:
        verb, facts = rows["no_change"], {"no_change_needed"}
    elif status == "no_change":
        # The repair worker reports a failure not caused by the patch:
        # `request_ci_rerun` when the task carries no feedback and
        # `test_reruns` remains (the outcome then carries the receipt of the
        # rerun its run requested), else the outcome counts as
        # `reject_patch_proposal`, as both rows state.
        facts = {"failure_not_caused_by_patch"}
        verb = ("reject_patch_proposal" if engine.row_admitted(
            rec, "request_ci_rerun", policy=policy, now=now, facts=facts)
            else "request_ci_rerun")
        if verb == "request_ci_rerun":
            missing = ci_rerun.receipt_problem(outcome, rec)
            if missing:
                details["rerun"] = missing
                return _unusable(rec, f"the rerun of the failed jobs: {missing}", now=now,
                                 policy=policy, details=details, outcome=outcome, run=run)
            rerun = outcome["rerun"]
            details["rerun"] = {
                "status": rerun["status"],
                "runs": [{k: int(r[k]) for k in ("run_id", "from_attempt", "run_attempt")}
                         for r in rerun["runs"][:ci_rerun.MAX_RUNS]]}
    elif status == "answered" and "answered" in rows:
        # The worker answered every question its task carried and changed
        # nothing; its run posted the answers on the development PR.
        verb, facts = rows["answered"], {"feedback_answered"}
        details["answered"] = [int(i) for i in outcome.get("answered") or []][:128]
    elif status == "needs_clarification":
        # The worker asks a question that only a human can answer: it is no
        # rejected proposal and charges nothing. The question is stored
        # (bounded and redacted) as evidence and named in the event, which
        # the tracking issue shows; the human's answer is steering that the
        # next task carries.
        verb, facts = rows["clarify"], {"clarification_needed"}
        question = worker_report.question_evidence(
            rec, outcome.get("reason"), now=now, policy=policy, run=run,
            task=outcome.get("task"), revision=revision)
        staged.append(("evidence", question))
        details["question_evidence_id"] = question["evidence_id"]
        details["question"] = question["summary"]
    elif status in ("rejected", "worker_blocked"):
        verb, facts = "reject_patch_proposal", {"proposal_rejected_or_blocked"}
    else:
        raise lifecycle.TransitionError(f"no row folds a patch Result with status {status!r}")
    if status == "worker_blocked":
        rehearsal = _rehearsal_evidence(rec, outcome, run, policy, now)
        staged.append(("evidence", rehearsal))
        details["evidence_id"] = rehearsal["evidence_id"]
    # The report and the patch of every attempt are kept for the later
    # tasks, whatever row folds the Result.
    staged.extend(report_evidence(
        rec, outcome, verb, now=now, policy=policy, run=run, details=details,
        revision=revision,
        extra={"question_evidence_id": details.get("question_evidence_id"),
               "rehearsal_evidence_id": details.get("evidence_id")
               if status == "worker_blocked" else None}))
    scope = rec.get("scope_paths")
    if verb in lifecycle.PUSHED_VERBS:
        scope, added, problem = extended_scope(rec.get("scope_paths"),
                                               outcome.get("changed_files"))
        if added:
            details["scope_extension"] = added
        elif problem:
            details["scope_extension_not_recorded"] = problem[:200]
    match engine.dispatch(engine.try_apply_transition(
            rec, verb, policy=policy, now=now, cause_id=cause, facts=facts, values=values,
            details=details), ("tick", "fold_patch_result")):
        case engine.Applied() as out:
            pass
        case engine.Skip(refused) if verb in ("record_pushed_patch", "reject_pushed_patch"):
            # The first pushed patch: its development PR is opened before the
            # Result is folded, whether the checks accepted the head or not. A
            # rejected head folded without its PR would get the PR from
            # `development.fix_needed`, which enters the CI wait.
            raise ResultDeferred(
                f"the Result is folded once the development PR is open: {refused.detail}",
                [], head=outcome["head"])
        case engine.Skip(refused):
            raise engine.TransitionRefused(refused, ("tick", "fold_patch_result"))
        case engine.LateEffect(refused):
            return late_fold(rec, outcome, refused, now=now, policy=policy,
                             worker_run_id=worker_run_id, staged=staged)
        case engine.Bug(refused):
            raise engine.TransitionRefused(refused, ("tick", "fold_patch_result"))
    new = out.record
    if out.verb in lifecycle.PUSHED_VERBS:
        # Beside the row: the pushed files that no admitted path matches
        # join the admitted scope (the extension the check after the push
        # admitted for a repair backed by review feedback, which may change a
        # path the plan missed).
        new = engine.record_beside(new, "patch_pushed", now=now, scope_paths=scope)
    if out.verb == "request_ci_rerun" and outcome["rerun"]["status"] == "rerun":
        # Beside the row: the attempt each run was read back at, so a CI
        # snapshot older than the rerun is read again (``ci_rerun.awaited``).
        new = engine.record_beside(new, "ci_rerun_recorded", now=now, ci_rerun=ci_rerun.recorded(
            outcome["rerun"]["head_sha"], outcome["rerun"]["runs"]))
    schemas.validate("contribution", new)
    staged.extend([("contributions", new), ("events", out.event)])
    return new, staged


# The lists of a tick report that name what the tick asks the workflow to launch.
_EFFECT_LISTS = ("requested_effects", "task_launches")


def _touched(out: TickOutput, contribution_id: str) -> list[str]:
    """What ``out`` stages or requests for one contribution."""
    found = [f"staged {kind}" for kind, record in out.staged
             if record.get("contribution_id") == contribution_id]
    requests = [(name, item) for name in _EFFECT_LISTS for item in out.report.get(name) or []]
    found += [name for name, item in requests if item.get("contribution_id") == contribution_id]
    return found


def counted_errors(snap: Snapshot, failures) -> list[isolation.ContributionFailure]:
    """The failures that may be a bug of the pipeline in every contribution:
    not a failed read, not a pause trusted code asked for, and not an error
    in a contribution that is already stopped, which changes nothing, or
    only stops it again at the new version of the pipeline code."""
    return [f for f in failures if isinstance(f, isolation.ProcessingError)
            and not isinstance(f, isolation.ContributionPause)
            and not _already_stopped(snap, f.contribution_id)]


def tick(api: collect.Api, snap: Snapshot, *, policy: dict, now: datetime,
         run_id: str | None = None, **inputs: Any) -> TickOutput:
    """Reconcile the contributions of ``snap`` (those of one tracking issue),
    each isolated from the others.

    ``inputs`` are the collected inputs of ``_tick``. Staging is all or
    nothing per contribution. When the processing of one contribution fails,
    the whole tick is computed again from the committed state without that
    contribution: nothing is staged for it and no effect is requested for
    it, and it still counts as an existing contribution for the others.

    * A collector failure (``isolation.CollectorFailure``) skips the
      contribution for the tick: no state change, no pause, an entry in the
      report under ``skipped_contributions``.
    * An unexpected error (``isolation.ProcessingError``) in one contribution
      is followed by ``pause_on_processing_error`` on its committed record;
      the record and the event are the only things staged for it. The error
      is listed under ``alerts`` and ``processing_errors``. A contribution
      that is already stopped, or terminal, is not paused again and gets no
      event.
    * A pause requested by trusted code (``isolation.ContributionPause``,
      such as an accepted Result whose report cannot be stored) is handled
      like an unexpected error of its contribution, but never counts toward
      the limit below: any number of them leave the tick going.
    * An unexpected error in a contribution that is already paused (the
      controller's own stop, or a human's) does not count toward the limit
      either: it changes nothing, or only stops it again at the new version
      of the pipeline code.
    * Unexpected errors in two or more contributions, a pause that cannot be
      applied, and every exception outside a contribution stop the tick:
      ``isolation.TickFailure`` or the original exception is raised and
      nothing is returned to commit.
    """
    iso = now.isoformat()
    failures: dict[str, isolation.ContributionFailure] = {}
    while True:
        # Each attempt works on its own copy of the committed state, so a
        # failed attempt leaves nothing behind.
        work = copy.deepcopy(snap)
        try:
            out = _tick(api, work, policy=policy, now=now, skip=frozenset(failures), **inputs)
            break
        except isolation.ContributionFailure as failure:
            if failure.contribution_id in failures:
                raise isolation.TickFailure(
                    f"{failure.contribution_id} was processed although it is skipped: {failure}"
                ) from failure
            failures[failure.contribution_id] = failure
            LOG.warning("%s failed (%s: %s); the tick is computed again without it",
                        failure.contribution_id, type(failure).__name__, failure)
            errors = counted_errors(snap, failures.values())
            if len(errors) > 1:
                raise isolation.TickFailure(
                    "processing failed for more than one contribution in one tick; the tick "
                    "stops, nothing is committed, and no contribution is paused: "
                    + "; ".join(f"{d['contribution']} ({d['step']}: {d['error_class']}: "
                                f"{d['message']})"
                                for d in (isolation.describe(f, run_id) for f in errors)),
                    tuple(errors)) from failure
    # The caller's snapshot follows the attempt that succeeded.
    snap.consumed.clear()
    snap.consumed.update(work.consumed)

    out.failures = list(failures.values())
    # Both lists are in the report only when the tick did not process a
    # contribution.
    skipped: list[dict] = []
    errored: list[dict] = []
    alerts = out.report["controller"]["alerts"]
    committed = {c["contribution_id"]: c for c in snap.contributions.values()}
    for cid, failure in failures.items():
        touched = _touched(out, cid)
        if touched:
            raise isolation.TickFailure(
                f"{cid} failed in this tick but the tick still holds {', '.join(touched)} for it")
        description = isolation.describe(failure, run_id)
        if isinstance(failure, isolation.CollectorFailure):
            skipped.append(
                description | {"decision": "skipped for this tick: no state change, no pause"})
            continue
        record = committed.get(cid)
        outcome = None
        if record is not None:
            try:
                # A stop of the controller from an earlier version of the
                # pipeline code, resumed in this tick and failing again, is
                # stopped again at the version that ran.
                # An automatic resume that itself fails is left out: the
                # stop stays as it was and is not stopped again at this
                # version. The failure is in the decision and the alert, and
                # the version that attempted it is recorded on the stop
                # (``restop_attempted``), so the resume is attempted once per
                # version of the pipeline code, not on every tick.
                resume_failure = None
                try:
                    restops = _restop_steps(record, policy=policy, now=iso,
                                            version=inputs.get("pipeline"))
                except Exception as resume_error:
                    restops = []
                    resume_failure = (f"{type(resume_error).__name__}: "
                                      f"{isolation.clean_text(resume_error)}")[:500]
                    attempted = _restop_attempted(record, now=iso, version=inputs.get("pipeline"))
                    if attempted is not None:
                        out.staged.append(("contributions", attempted))
                        record = attempted
                for step in restops:
                    out.staged.extend([("contributions", step.record), ("events", step.event)])
                    record = step.record
                outcome = pause_on_processing_error(record, description, policy=policy, now=iso,
                                                    version=inputs.get("pipeline"))
            except Exception as error:
                raise isolation.TickFailure(
                    f"pause_on_processing_error could not be applied to {cid} after "
                    f"{description['error_class']} in {description['step']}: "
                    f"{isolation.clean_text(error)}") from error
        decision = "not paused: no committed record"
        if outcome is not None:
            # The last resort: no refusal of the pause raises.
            match engine.dispatch(outcome, ("tick", "tick"), PROCESSING_ERROR_VERB):
                case engine.Applied() as paused:
                    out.staged.extend([("contributions", paused.record),
                                       ("events", paused.event)])
                    decision = "paused by the controller"
                case engine.Skip(refused):
                    decision = f"not paused again: {refused.detail}"
            if resume_failure:
                decision += f"; the automatic resume of the earlier stop failed: {resume_failure}"
        errored.append(description | {"decision": decision})
        alerts.append({"contribution": cid,
                       "alert": (f"processing error in {description['step']}: "
                                 f"{description['error_class']}: {description['message']}; "
                                 f"everything staged for it was discarded; {decision}")})
    if skipped:
        out.report["skipped_contributions"] = skipped
    if errored:
        out.report["processing_errors"] = errored
    return out


PROCESSING_ERROR_VERB = "pause_on_processing_error"


def _already_stopped(snap: Snapshot, cid: str) -> bool:
    """Whether the committed record of ``cid`` is paused: a failure in it
    stops nothing more and never stops the tick."""
    return any(c["contribution_id"] == cid and c.get("paused")
               for c in snap.contributions.values())


def _restop_steps(record: dict, *, policy: dict, now: str,
                  version: str | None) -> list[engine.Applied]:
    """The rows that stop again, at the version of the pipeline code that
    ran, a record the controller paused for an error at an earlier version:
    ``resume_pause`` (the tick variant), whose record the stop then takes
    over. Empty when the record is not such a stop or ran at that version, so
    the stop stays as it is."""
    if version is None or record.get("paused_at_commit") == version:
        return []
    resumed = _resume_after_error(record, policy=policy, now=now, version=version)
    return [resumed] if resumed is not None else []


def _restop_attempted(record: dict, *, now: str, version: str | None) -> dict | None:
    """The record of a controller stop whose automatic resume failed at
    ``version``, with that version as `paused_at_commit` (the write beside a
    row ``restop_attempted``, no row of the table): the resume is attempted
    again only at another version of the pipeline code. ``None`` when the
    stop is not one the controller resumes or the version is unknown."""
    if version is None or not engine.paused_for_error(record) \
            or record.get("paused_at_commit") == version:
        return None
    return engine.record_beside(record, "restop_attempted", now=now, paused_at_commit=version)


def pause_on_processing_error(record: dict, description: dict, *, policy: dict,
                              now: str, version: str | None = None
                              ) -> engine.Applied | engine.Refused:
    """Take the table's ``pause_on_processing_error`` on the committed record.

    It sets ``paused`` with the error as ``paused_reason``, ``paused_by``
    ``controller`` and ``paused_at``, and clears the requested task; from an ``agent_running`` state
    it leads to the state in which the task is due. ``paused_at_commit``
    records ``version``, the pipeline code that ran, so the controller
    resumes the stop once that code changed. The row is refused,
    and nothing changes, when the contribution is already paused or
    terminal; its caller handles every refusal (``engine.HANDLING``).
    """
    reason = isolation.pause_reason(description)
    details = {k: description[k] for k in ("step", "error_class", "message", "run_id")}
    return engine.try_apply_transition(record, PROCESSING_ERROR_VERB, policy=policy, now=now,
                                       cause_id=description["run_id"],
                                       facts={"processing_error"},
                                       values={"paused_reason": reason,
                                               "paused_at_commit": version},
                                       details=details)


def read_provision(api: collect.Api, outcome: dict, record: dict) -> dict:
    """The outcome of the provisioning pass of this run, with the
    reconciler's own read of the fork and its development branch (``read``)
    when the pass reported them: the controller takes `provision_fork` only
    on this read. A read that fails adds nothing, which the controller folds
    as a temporary failure."""
    if outcome.get("status") != "provisioned":
        return outcome
    # The fork the pass used: at the name the record holds, else at the
    # default name of its upstream, else at its legacy name
    # (`provisioning.fork_names`), the first that answers.
    # A read that fails otherwise than with a 404 adds nothing.
    for name in provisioning.fork_names(record):
        try:
            repo = api.get(f"/repos/{name}")
        except collect.CollectError as error:
            if "HTTP 404" in str(error):
                continue
            return outcome
        try:
            head = collect.branch_head(api, name, branches.DEV_REF)
        except collect.CollectError:
            return outcome
        break
    else:
        return outcome
    if not isinstance(repo, dict) or not head:
        return outcome
    return dict(outcome, read={"repository_id": repo.get("id"), "name": repo.get("full_name"),
                               "parent_id": (repo.get("parent") or {}).get("id"),
                               "head_sha": head["head"]})


# The phases in which a record holds the fork it develops on.
_FORK_PHASES = ("development", "handoff", "upstream_review", "release_wait")


tree_version = pipeline_failure.tree_version


def pipeline_version(code_root: Path | None = None) -> str | None:
    """The version of the pipeline code that runs: the SHA-256 of the
    top-level git tree of ``HEAD`` without `.state`, so the state commit of
    every tick does not change it and a shallow checkout reads it as well.
    ``None`` when git cannot read it; then nothing is resumed for a code
    change."""
    root = code_root or REPOSITORY_ROOT
    try:
        listing = subprocess.run(["git", "-C", str(root), "ls-tree", "HEAD"],
                                 capture_output=True, check=True, text=True, timeout=60).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return tree_version(listing.splitlines())


def _resume_after_error(record: dict, *, policy: dict, now: str,
                        version: str | None) -> engine.Applied | None:
    """The controller's resume of its own stop after a processing error
    (``resume_pause`` taken by the tick): once the pipeline code changed
    since the pause (``paused_at_commit`` differs from ``version``, or the
    pause recorded none), while the stop is not stale. ``None`` when the row is not taken; a retry that fails again
    pauses at the new version."""
    if not engine.paused_for_error(record):
        return None
    changed = version is not None and record.get("paused_at_commit") != version
    match engine.dispatch(engine.try_apply_transition(
            record, "resume_pause", policy=policy, now=now,
            cause_id=f"pipeline:{(version or 'unknown')[:12]}",
            facts={"pipeline_changed_since_pause"} if changed else set(),
            details={"automatic": True, "paused_at_commit": record.get("paused_at_commit"),
                     "pipeline_version": version,
                     "paused_reason": str(record.get("paused_reason") or "")[:500]}),
            ("tick", "_resume_after_error")):
        case engine.Applied() as out:
            return out
        case engine.Skip(_refused):
            return None
        case engine.Bug(refused):
            raise engine.TransitionRefused(refused, ("tick", "_resume_after_error"))


# The row a loaded record that breaks an invariant of its state takes when
# the invariant names none, or none leaves its state.
DEFAULT_HEAL = "pause_on_processing_error"


def heal_verb(record: dict, name: str) -> str:
    """The row that heals the invariant ``name`` the record breaks when the
    controller plans nothing that establishes it: the last of the
    invariant's (``Invariant.heal``) when its state has that row, else the
    controller's stop (``DEFAULT_HEAL``)."""
    heal = lifecycle.INVARIANTS[name].heal
    state = engine.state_key(record)
    if heal and any(e.verb == heal[-1] for e in lifecycle.state_edges(state)):
        return heal[-1]
    return DEFAULT_HEAL


def _heal_invariant(record: dict, name: str, why: str, *, policy: dict, now: str,
                    version: str | None) -> engine.Applied | str:
    """Take the row that heals a loaded record that breaks the invariant
    ``name`` of its state, never an edit by hand: the invariant's row, or
    the controller's stop with the reason `invariant_violation: <state>
    requires <name>`. A record that waits for CI on a published head without
    its development PR takes no row here: the next pass of the controller
    opens the PR of that head and reads it back (`open_development_pr`);
    only when no such head exists, or the calls are spent, does it wait for
    a human (`record_pr_mismatch`). Why
    not, when no row is taken: ``HEALING`` for the PR to open, a paused
    record is healed by the first tick after the resume, and a stopped or
    ended one is not stopped again."""
    state = engine.state_key(record)
    reason = f"invariant_violation: {state} requires {name}: {why}"[:2000]
    if name == "dev_pr" and not record.get("paused"):
        head = decide.pushed_head_without_pr(record, None, None)
        if head:
            return f"{HEALING}: the controller opens the development PR of {head} in its next pass"
    verb = heal_verb(record, name)
    if verb == DEFAULT_HEAL:
        outcome = engine.try_apply_transition(
            record, DEFAULT_HEAL, policy=policy, now=now, cause_id=f"invariant:{name}",
            facts={"processing_error"},
            values={"paused_reason": reason, "paused_at_commit": version},
            details={"invariant": name, "why": why[:500]})
    else:
        outcome = engine.try_apply_transition(
            record, verb, policy=policy, now=now, cause_id=f"invariant:{name}",
            facts=HEAL_FACTS[verb], details={"invariant": name, "mismatch": reason[:500]})
    match engine.dispatch(outcome, ("tick", "_heal_invariant"), verb):
        case engine.Applied() as out:
            return out
        case engine.Skip(refused):
            return f"{verb} is refused ({refused.kind}): {refused.detail}"
        case engine.Bug(refused):
            raise engine.TransitionRefused(refused, ("tick", "_heal_invariant"))


# The prefix of what `_heal_invariant` returns for a record that the
# controller heals by an effect of its own, with no row taken in the load.
HEALING = "healing"

# What a heal row establishes about the record it heals: a record that names
# no development PR cannot match one on GitHub.
HEAL_FACTS: dict[str, set[str]] = {
    "record_pr_mismatch": {"development_pr_mismatch"},
}


def development_branch_problem(record: dict) -> str | None:
    """Why a record does not develop on the development branch
    (``branches.problem``), or ``None``."""
    fork = record.get("fork")
    if record.get("phase") not in _FORK_PHASES or not isinstance(fork, dict):
        return None
    problem = branches.problem(fork)
    return f"{problem}; no row of the table handles it" if problem else None


def newest_publications(publications: list[dict]) -> list[dict]:
    """The publications of a tick, the newest artifact of each contribution
    revision unmarked and every older one marked ``superseded``. A
    development reset or an infrastructure retry can leave multiple
    artifacts for the same immutable contribution revision. Only the newest
    is folded; an older one no longer matches anything once the newest is
    folded, so it takes `record_late_effect` like every other Result that
    matches nothing."""
    latest: dict[tuple[str, int], tuple[tuple[int, int], dict]] = {}
    superseded = []
    for pub in publications:
        task = pub.get("task") or {}
        cid, revision = task.get("contribution_id"), task.get("revision")
        if not isinstance(cid, str) or not isinstance(revision, int):
            continue
        def numeric(value):
            try:
                return int(value or 0)
            except (TypeError, ValueError):
                return 0
        rank = (numeric(pub.get("publication_artifact_id")), numeric(pub.get("worker_run_id")))
        key = (cid, revision)
        prior = latest.get(key)
        if prior is None or rank > prior[0]:
            if prior is not None:
                superseded.append(prior[1])
            latest[key] = (rank, pub)
        else:
            superseded.append(pub)
    return [item[1] for item in latest.values()] + [
        dict(pub, superseded=True) for pub in superseded]


# The remote effects of one tracking issue: from its records and their
# evidence to the outcomes of the provisioning and of the effects, by
# contribution.
Act = Callable[[list[dict], dict[str, dict]], tuple[dict[str, dict], dict[str, dict]]]


def merge_report(into: dict, part: dict) -> None:
    """Merge the report of one tracking issue into the report of the tick:
    a list is extended and a mapping merged, key by key. An alert that names
    no contribution is a fact of the tick, kept once."""
    for key, value in part.items():
        if key not in into:
            into[key] = value
        elif isinstance(value, list):
            if key == "alerts":
                value = [a for a in value if "contribution" in a or a not in into[key]]
            into[key].extend(value)
        elif isinstance(value, dict):
            merge_report(into[key], value)


def _committed_tasks(snap: Snapshot) -> list[dict]:
    """The task files of ``snap``. One without ``run_id`` was not launched,
    and one whose ``run_id`` is ``None`` by a run nobody knows."""
    return [e for e in snap.evidence.values() if e.get("kind") == task_build.KIND]


def new_report() -> dict[str, Any]:
    """The report of a tick before any tracking issue: every list it always
    holds."""
    return {name: [] for name in (
        "publications", "task_recovery", "observation", "requested_effects", "conversation",
        "work_history", "work_task", "task_launches")}


def _tick(api: collect.Api, snap: Snapshot, *, policy: dict, now: datetime,
          publications: list[dict], comments: list[dict] | None = None,
          observe: bool = True, task_runs: list[dict] | None = None,
          **inputs: Any) -> TickOutput:
    """One attempt at the reconciliation (``tick``)."""
    publications = newest_publications(publications)
    known = {c["contribution_id"] for c in snap.contributions.values()}
    # A task whose Result a publication of this tick names, or that has a
    # run already, is never allocated again under the same id.
    collected = frozenset(key for key in (
        (pub.get("task") or {}).get("dedupe_key") for pub in publications)
        if isinstance(key, str))
    out = _tick_issue(
        api, snap, policy=policy, now=now,
        publications=[pub for pub in publications
                      if (pub.get("task") or {}).get("contribution_id") in known],
        comments=comments or [], observe=observe, task_runs=task_runs, collected=collected,
        spent_tasks=collected | {r["name"] for r in task_runs or []
                                 if isinstance(r.get("name"), str)}
        | {task["data"]["dedupe_key"] for task in _committed_tasks(snap)
           if "run_id" in task}, **inputs)
    out.report["publications"][:0] = [
        {"ignored": "unknown contribution"} for pub in publications
        if (pub.get("task") or {}).get("contribution_id") not in known]
    out.report["provisioning"] = out.report["controller"]["provisioning"]
    out.report["effects"] = out.report["controller"]["effects"]
    # The run ids a tick launched and did not publish.
    out.staged.extend(listed_run_ids(snap.evidence, task_runs if observe else None))
    out.staged = observe_ci.dedupe(out.staged)
    return out


def _tick_issue(api: collect.Api, snap: Snapshot, *, policy: dict, now: datetime,
                publications: list[dict], comments: list[dict],
                collected: frozenset[str], spent_tasks: frozenset[str],
                others: list[dict] | None = None, issues: list[dict] | None = None,
                acceptances: dict[int, int] | None = None,
                observe: bool = True, task_runs: list[dict] | None = None,
                tracking_issues: dict | None = None,
                deleted_issues: frozenset[int] = frozenset(),
                run_readings: dict[str, dict] | None = None, manual: bool = False,
                upstream_snapshots: dict | None = None, act: Act | None = None,
                tracked_pulls: dict[str, dict] | None = None,
                skip: frozenset[str] = frozenset(), pypi=None,
                pipeline: str | None = None, durable: bool = True) -> TickOutput:
    """Fold, act, decide, for the contributions of one tracking issue
    (``snap.contributions``), with the publications, intake issue and
    comments of that issue. ``others`` are the committed records of every
    other contribution, which only intake and the fork clash of a
    provisioning outcome read, ``collected`` the task ids a publication of
    this tick names, and ``spent_tasks`` the task ids never allocated again.
    ``act`` makes the remote effects that are due (``remote_effects``).
    ``skip`` names the contributions the tick does not process. Every step
    that works on one contribution runs in an ``isolation.contribution``
    block; an exception that leaves such a block reaches ``tick`` attributed
    to that contribution. ``pypi`` reads PyPI (``collect.pypi_project`` by
    default)."""
    out = TickOutput()
    iso = now.isoformat()
    contributions = dict(snap.contributions)
    by_cid = {c["contribution_id"]: k for k, c in contributions.items()}

    # Development happens on the record's development branch, beside its
    # upstream branch. A record that names no valid pair is a shape no row
    # of the table handles: it is an unexpected processing error of that
    # contribution, never acted on.
    for c in contributions.values():
        if c["contribution_id"] in skip:
            continue
        with isolation.contribution(c["contribution_id"], "record_shape"):
            problem = development_branch_problem(c)
            if problem:
                raise lifecycle.TransitionError(problem)

    # The controller resumes its own stop after a processing error once the
    # pipeline code changed, and a record that breaks an invariant of its
    # state (soft at load) takes the row that heals it; both before anything
    # else reads the record.
    resumed, violations, load_alerts = [], [], []
    for key, c in list(contributions.items()):
        cid = c["contribution_id"]
        if cid in skip:
            continue
        with isolation.contribution(cid, "resume_after_error"):
            out_resume = _resume_after_error(c, policy=policy, now=iso, version=pipeline)
            if out_resume is not None:
                c = contributions[key] = out_resume.record
                out.staged.extend([("contributions", c), ("events", out_resume.event)])
                resumed.append({"contribution": cid, "revision": c["revision"]})
        with isolation.contribution(cid, "invariants"):
            for name, why in engine.invariant_problems(c)[:1]:
                healed = _heal_invariant(c, name, why, policy=policy, now=iso, version=pipeline)
                applied = isinstance(healed, engine.Applied)
                planned = not applied and healed.startswith(HEALING)
                entry = {"contribution": cid, "state": engine.state_key(c), "invariant": name,
                         "why": why, "heal": healed.verb if applied else
                         "open_development_pr" if planned else None}
                violations.append(entry)
                # The alert is made once: not again while calls of the effect
                # that heals it were counted, and not for a paused record
                # that waits for CI without a PR (the heal happens after the
                # resume).
                retried = int(engine.github_failures(c)["count"]) > 0
                quiet = (c.get("paused") and name == "dev_pr") or (planned and retried)
                if applied or not quiet:
                    load_alerts.append({
                        "contribution": cid,
                        "alert": (f"invariant violation: {entry['state']} requires {name}: "
                                  f"{why}; "
                                  + (f"healed by {healed.verb}" if applied else
                                     healed if planned else
                                     f"not healed in this tick: {healed}"))})
                if applied:
                    c = contributions[key] = healed.record
                    out.staged.extend([("contributions", c), ("events", healed.event)])
    # Both lists are in the report only when the tick found something.
    if resumed:
        out.report["resumed_after_error"] = resumed
    if violations:
        out.report["invariant_violations"] = violations

    # 1. Publication outcomes from finished workers, the newest artifact of
    # each revision folded (``newest_publications``).
    pubs_report = []
    # Contributions whose Result was deferred in this tick: its task is not
    # missing, the artifact is read again once the development PR is open,
    # so dispatch recovery leaves them alone.
    deferred_cids: set[str] = set()
    # The heads of the pushed Results deferred in this tick, read on the
    # branch: the controller opens the development PR of each.
    pushed_heads: dict[str, str] = {}
    for pub in publications:
        cid = (pub.get("task") or {}).get("contribution_id")
        if cid not in by_cid or cid in skip:
            continue
        with isolation.contribution(cid, "publication"):
            key = by_cid[cid]
            rec = contributions[key]
            pid = pub.get("publication_artifact_id")
            if bool(pid) and pid in (rec.get("processed_results") or []):
                # Already folded in by an earlier tick, or already recorded as a
                # late effect: the audit event is written once per artifact.
                continue
            if pub.get("superseded") and not pid:
                # Without an artifact id there is nothing to record it once by.
                pubs_report.append({"contribution": cid, "ignored": "superseded publication artifact"})
                continue
            before = rec
            if pid:
                rec = dict(rec, processed_results=(
                    (rec.get("processed_results") or []) + [pid])[-PROCESSED_RESULTS:])
                contributions[key] = rec
            unrequested = ("superseded publication artifact" if pub.get("superseded")
                           else result_mismatch(rec, pub))
            if unrequested:
                # The table's `record_late_effect`: a Result that does not match
                # the current generation, revision, and a requested task is recorded
                # for audit and never folded, in every state. A branch effect it
                # carried is seen by head observation.
                extra: dict[str, Any] = {}
                staged_ids = {r["evidence_id"] for kind, r in out.staged if kind == "evidence"}
                reported = [item for item in late_report_evidence(
                    rec, pub, now=iso, policy=policy, known=snap.evidence, details=extra)
                    if item[1]["evidence_id"] not in staged_ids]
                out.staged.extend(reported + [("contributions", rec), ("events", _late_effect(
                    rec, pub, unrequested, policy=policy, now=iso, extra=extra))])
                pubs_report.append({"contribution": cid, "ignored": unrequested})
                continue
            pub = pushed_outcome(pub)
            if reads_branch(pub):
                # The controller accepts a pushed Result by reading the branch
                # head itself and comparing it with the head the Result names,
                # and it trusts no report of a push that failed or of a
                # branch that moved: it reads the branch for those too.
                task = pub.get("task") or {}
                try:
                    found = collect.branch_head(api, str(task.get("fork")),
                                                str(task.get("ref") or lifecycle.work_ref(rec)))
                    pub = dict(pub, branch_head=(found or {}).get("head"))
                except (collect.CollectError, OSError) as error:
                    contributions[key] = before
                    deferred_cids.add(cid)
                    pubs_report.append({"contribution": cid, "status": pub.get("status"),
                                        "deferred": f"the branch head could not be read: "
                                                    f"{isolation.clean_text(error, 300)}"})
                    continue
            try:
                rec, staged = apply_publication(rec, pub, now=iso, policy=policy,
                                                worker_run_id=pub.get("worker_run_id"),
                                                evidence=snap.evidence, pypi=pypi)
            except ResultDeferred as deferred:
                # Not folded: the artifact is read again in a later tick.
                contributions[key] = before
                out.staged.extend(deferred.staged)
                if deferred.head:
                    pushed_heads[cid] = deferred.head
                deferred_cids.add(cid)
                pubs_report.append({"contribution": cid, "status": pub.get("status"),
                                    "deferred": deferred.reason[:500]})
                continue
            contributions[key] = rec
            out.staged.extend(staged)
            pubs_report.append({"contribution": cid, "status": pub.get("status"), "reason": pub.get("reason")})
    out.report["publications"] = pubs_report

    # 1b. A launched task whose run ended, or never started, without a
    # usable Result is recovered by the table's rows; no deadline applies.
    # A completed run is without a usable Result once a publication of this
    # tick names its task, or once it ended without one (``run_readings``).
    staged, rep = task_run_recovery(contributions, runs=task_runs, readings=run_readings,
                                    now=now, policy=policy,
                                    skip=frozenset(skip) | deferred_cids,
                                    evidence=snap.evidence, collected=collected,
                                    pipeline=pipeline, manual=manual)
    out.staged.extend(staged)
    out.report["task_recovery"] = rep
    held_alerts = [{"contribution": entry["contribution"], "alert": entry["alert"]}
                   for entry in rep if entry.get("alert")]

    # 2. Live branch and CI observation.
    if observe:
        contracts = {e["evidence_id"]: e for e in snap.evidence.values() if e.get("kind") == "target_contract"}
        obs = observe_ci.observe(api, contributions=contributions,
                                 contracts=contracts, policy=policy, now=iso,
                                 evidence=snap.evidence, skip=skip, audited=snap.audited,
                                 pypi=pypi)
        for kind, r in obs.staged:
            if kind == "contributions":
                contributions[by_cid[r["contribution_id"]]] = r
        out.staged.extend(obs.staged)
        out.report["observation"] = obs.report

    # 3. The remote effects that are due in the state just folded, each read
    # back before the controller folds its outcome below.
    evidence = _tick_evidence(snap, out)
    provisions, effect_outcomes = act(
        [c for c in contributions.values() if c["contribution_id"] not in skip],
        evidence) if act else ({}, {})
    provisions = {cid: made for cid, made in provisions.items()
                  if cid in by_cid and cid not in skip
                  and isinstance(made, dict) and made.get("contribution_id") == cid}
    for cid, made in provisions.items():
        with isolation.contribution(cid, "provisioning_readback"):
            provisions[cid] = read_provision(api, made, contributions[by_cid[cid]])

    # 4. Commands, intake and work selection (controller). The failing CI job
    # of a head is decided from the evidence the record names, including the
    # evidence this tick recorded.
    handoff_observations = {item["contribution"]: item["handoff"]
                            for item in out.report.get("observation") or []
                            if isinstance(item.get("handoff"), dict)}
    upstream_pr_observations = {item["contribution"]: item["upstream_pr"]
                                for item in out.report.get("observation") or []
                                if isinstance(item.get("upstream_pr"), dict)}
    upstream_branch_pulls = {item["contribution"]: item["upstream_branch_pulls"]
                             for item in out.report.get("observation") or []
                             if isinstance(item.get("upstream_branch_pulls"), list)}
    observed_dev_heads = {item["contribution"]: item["observed_head"]
                          for item in out.report.get("observation") or []
                          if item.get("development") is True
                          and isinstance(item.get("observed_head"), str)}
    res = decide.tick(contributions=contributions, consumed=snap.consumed, policy=policy,
                      inputs=decide.Inputs(now=now, issues=issues or [], comments=comments,
                                           handoff_observations=handoff_observations,
                                           upstream_pr_observations=upstream_pr_observations,
                                           upstream_branch_pulls=upstream_branch_pulls,
                                           tracked_pulls=tracked_pulls or {},
                                           observed_dev_heads=observed_dev_heads,
                                           pushed_heads=pushed_heads,
                                           tracking_issues=tracking_issues or {},
                                           deleted_issues=deleted_issues,
                                           upstream_snapshots=upstream_snapshots or {},
                                           acceptances=acceptances or {},
                                           spent_tasks=spent_tasks,
                                           provisions=provisions,
                                           effects=effect_outcomes),
                      skip=skip, evidence=evidence, others=others or [])
    out.staged.extend(res.staged)
    # The steps below write beside the records as the controller left them,
    # never over what it staged.
    for kind, r in res.staged:
        if kind == "contributions" and r["contribution_id"] in by_cid:
            contributions[by_cid[r["contribution_id"]]] = r
    out.report["controller"] = res.report
    res.report["alerts"][:0] = load_alerts
    res.report["alerts"].extend(held_alerts)
    out.report["requested_effects"] = res.requested_effects
    # 4b. The conversation ledger of every contribution that is not ended:
    # every list of the tracking issue, the development PR and the upstream
    # PR is read in full (through the HTTP cache), and what is new or
    # changed is recorded. The reads are kept for the histories below.
    # 5. The history of every requested task that has none yet, normally
    # recorded in the tick that allocates it, built from all the evidence of
    # the contribution. A failed conversation read defers only the history:
    # the allocation is committed and its run is not launched until a later
    # tick records its history; a list that is gone for good is recorded as
    # unreadable, and one that still fails once the task has waited
    # ``CONVERSATION_FAILURE_GRACE`` is read without. The log of the failing
    # CI run the task repairs is waited for the same way.
    reads: dict[str, dict] = {}
    if observe:
        out.report["conversation"] = conversation_ledger(
            api, contributions, out, snap, policy=policy, now=iso,
            tracking_issues=tracking_issues or {}, skip=skip, reads=reads)
        out.report["work_history"] = task_histories(
            api, contributions, out, snap, policy=policy, now=iso,
            tracking_issues=tracking_issues or {}, skip=skip, reads=reads)
        out.report["work_task"] = task_files(
            contributions, out, snap, policy=policy, now=iso, skip=skip)
    # 6. The runs of the tasks whose task file is committed with this tick,
    # within the cap on runs in flight; launched by ``launch_tasks``.
    out.report["task_launches"] = task_launches(
        contributions, out, snap.evidence, runs=task_runs if observe else None,
        policy=policy, now=iso, skip=skip, durable=durable) if observe else []
    return out


def listed_run_ids(evidence: dict[str, dict], runs: list[dict] | None
                   ) -> list[tuple[str, dict]]:
    """The committed task files without a run id whose run is listed in
    ``runs`` under its task id (``tasks.run_name``), each with the id of that
    run, the newest when several are. The launch step records the run id in
    a state commit of its own (``task_launch``); when that commit is not
    published, the next tick that lists the run records it here."""
    staged: dict[str, dict] = {}
    for run in runs or []:
        eid = task_build.evidence_id(run["name"]) if run.get("name") else None
        task = evidence.get(eid)
        if eid in staged or not task or task.get("kind") != task_build.KIND \
                or task["data"].get("dedupe_key") != run["name"] \
                or task.get("run_id") is not None:
            continue
        staged[eid] = dict(task, run_id=run["id"])
    return [("evidence", record) for record in staged.values()]


# How long a task waits for its history while a conversation list fails with an
# error that is not final (a 403, a 5xx, a rate limit): after that, the list
# is recorded as unreadable and the task proceeds without it.
CONVERSATION_FAILURE_GRACE = timedelta(hours=1)
# How long a requested task waits for its history and its task file before
# an alert says they are not recorded (its run is not launched without
# them): the conversation grace and a margin for the ticks that build them.
HISTORY_WAIT = CONVERSATION_FAILURE_GRACE + timedelta(hours=1)


def _waited(record: dict, now: str) -> timedelta:
    """How long the record's requested task has waited since it was
    requested."""
    try:
        requested = datetime.fromisoformat(str(record["active_task"]["requested_at"]))
        return datetime.fromisoformat(now) - requested
    except (KeyError, TypeError, ValueError):
        return timedelta(0)


def _latest_records(contributions: dict[str, dict], out: TickOutput) -> dict[str, dict]:
    latest = {c["contribution_id"]: c for c in contributions.values()}
    for kind, record in out.staged:
        if kind == "contributions":
            latest[record["contribution_id"]] = record
    return latest


def _tick_evidence(snap: Snapshot, out: TickOutput) -> dict[str, dict]:
    evidence = dict(snap.evidence)
    evidence.update({r["evidence_id"]: r for kind, r in out.staged if kind == "evidence"})
    return evidence


def conversation_ledger(api: collect.Api, contributions: dict[str, dict], out: TickOutput,
                        snap: Snapshot, *, policy: dict, now: str, tracking_issues: dict,
                        skip: frozenset[str], reads: dict[str, dict]) -> list[dict]:
    """Stage the ``conversation`` evidence of every contribution that is not
    ended (``lifecycle.TERMINAL``): every list of its places is read in full
    (``conversation.read``), and the item versions not recorded yet are
    recorded. A read that fails is reported and read again on the next
    tick; it holds nothing else. The reads that succeeded are kept in
    ``reads``, by contribution, for the histories of the same tick."""
    latest = _latest_records(contributions, out)
    evidence = _tick_evidence(snap, out)
    authority = policy["command_authority"]["actor_ids"]
    report = []
    for cid in sorted(latest):
        record = latest[cid]
        if cid in skip or record.get("phase") in lifecycle.TERMINAL:
            continue
        with isolation.contribution(cid, "conversation"):
            try:
                collected = conversation.read(
                    api, record, authority, now=now,
                    issue=tracking_issues.get(record["tracking_issue"]["number"]))
            except collect.CollectError as error:
                report.append({"contribution": cid,
                               "failed": isolation.clean_text(error)})
                continue
            reads[cid] = collected
            new = conversation.new_evidence(record, collected, evidence, policy=policy,
                                            now=now)
            entry = {"contribution": cid, "lists": len(collected["lists"]),
                     "items": len(collected["items"])}
            if collected.get("unreadable"):
                entry["unreadable"] = sorted(collected["unreadable"])
            if new is not None:
                evidence[new["evidence_id"]] = new
                out.staged.append(("evidence", new))
                entry["evidence_id"] = new["evidence_id"]
                entry["new"] = len(new["data"]["items"])
            report.append(entry)
    return report


def task_histories(api: collect.Api, contributions: dict[str, dict], out: TickOutput,
                   snap: Snapshot, *, policy: dict, now: str, tracking_issues: dict,
                   skip: frozenset[str], reads: dict[str, dict] | None = None) -> list[dict]:
    """Stage the ``work_history`` evidence of every requested task that has
    none yet (``task_history.evidence_id`` of its task id), built from the
    conversation read of this tick (``conversation_ledger``, kept in
    ``reads``; read here again when it failed there), and the
    ``ci_log`` evidence of the failing CI runs whose log is not recorded yet
    (``ci_logs``). The
    record as this tick leaves it is used, so a task allocated in this tick is
    covered. A conversation list that fails with an error that is not final
    defers the history, never the allocation, which the tick commits; it is
    read without, with an alert, once the task has waited
    ``CONVERSATION_FAILURE_GRACE`` since its committed ``requested_at``, so one
    failing list never holds the task. The run of a task is launched only
    once its history and its task file are committed (``task_launches``)."""
    latest = _latest_records(contributions, out)
    evidence = _tick_evidence(snap, out)
    authority = policy["command_authority"]["actor_ids"]
    reads = reads if reads is not None else {}
    report = []
    for cid in sorted(latest):
        if cid in skip:
            continue
        record = latest[cid]
        with isolation.contribution(cid, "work_history"):
            request = tasks.request_from_active(record)
            if request is None:
                continue
            eid = task_history.evidence_id(request["dedupe_key"])
            if eid in evidence:
                continue
            waited = _waited(record, now)
            degrade = waited >= CONVERSATION_FAILURE_GRACE
            try:
                collected = reads.get(cid) or conversation.read(
                    api, record, authority, now=now,
                    issue=tracking_issues.get(record["tracking_issue"]["number"]),
                    degrade=degrade)
            except collect.CollectError as error:
                # A list that fails with an error that is not final defers
                # only the history: the allocation is committed, so the
                # grace is measured from its durable ``requested_at``, and
                # the run is not launched until a later tick builds its
                # history (without that list once the grace is over).
                report.append({
                    "contribution": cid, "work": request["dedupe_key"],
                    "deferred": "a conversation list could not be read: "
                                f"{isolation.clean_text(error)}; the task has waited "
                                f"{int(waited.total_seconds()) // 60} minutes, and once it "
                                f"has waited {CONVERSATION_FAILURE_GRACE} its history is built "
                                "without the lists that still fail"})
                continue
            staged = []
            # The end of the log of the failing jobs of the newest failing
            # CI runs that have none recorded yet: read once, kept as
            # evidence, and carried by this history and every later one.
            last_ci = record.get("last_ci_evidence_id")
            logs, log_report = ci_logs.collect_new(api, cid, evidence, policy=policy, now=now,
                                                   final=last_ci if degrade else None)
            for log in logs:
                evidence[log["evidence_id"]] = log
                staged.append(("evidence", log))
            if log_report["unread"] and isinstance(last_ci, str) \
                    and last_ci in ci_logs.unread_ids(cid, evidence):
                # The log of the run the task repairs could not be read: the
                # history waits for it like for a conversation list, and after
                # the grace the failed read is recorded as unavailable.
                out.staged.extend(staged)
                report.append({
                    "contribution": cid, "work": request["dedupe_key"],
                    "deferred": "the log of the failing CI run could not be read; the task "
                                f"has waited {int(waited.total_seconds()) // 60} minutes, and "
                                f"once it has waited {CONVERSATION_FAILURE_GRACE} its history is "
                                "built with the log recorded as unavailable"})
                continue
            new = conversation.new_evidence(record, collected, evidence, policy=policy,
                                            now=now)
            if new is not None:
                evidence[new["evidence_id"]] = new
                staged.append(("evidence", new))
            history = task_history.build(record, record["active_task"], evidence,
                                         policy=policy, now=now, collected=collected)
            evidence[eid] = history
            out.staged.extend(staged)
            out.staged.append(("evidence", history))
            data = history["data"]
            entry = {"contribution": cid, "work": request["dedupe_key"],
                     "evidence_id": eid, "conversation": len(data["conversation"]),
                     "timeline": len(data["timeline"]),
                     "conversation_evidence_ids": [new["evidence_id"]] if new is not None
                     else [],
                     "ci_log_evidence_ids": [log["evidence_id"] for log in logs],
                     "conversation_unreadable": list(collected.get("unreadable") or [])}
            if log_report["unread"] or log_report["deferred"]:
                entry["ci_logs_not_read"] = log_report
            if collected.get("failed"):
                entry["conversation_failed"] = dict(collected["failed"])
                out.report["controller"]["alerts"].append({
                    "contribution": cid,
                    "alert": "conversation lists failing for longer than "
                             f"{CONVERSATION_FAILURE_GRACE}, read without them: "
                             + ", ".join(f"{k} (HTTP {v})" if isinstance(v, int)
                                         else f"{k} ({v})"
                                         for k, v in sorted(collected["failed"].items()))})
            report.append(entry)
    return report


def task_files(contributions: dict[str, dict], out: TickOutput, snap: Snapshot, *,
                    policy: dict, now: str, skip: frozenset[str]) -> list[dict]:
    """Stage the ``task`` evidence (``task_build``) of every requested task
    whose history is recorded and that has no task file yet, in the commit
    that records the history: the record as this tick leaves it is used, so
    a task allocated in this tick is covered. A task whose history is not
    recorded (a conversation read failed) gets its task file with it in a later
    tick, and one whose task cannot be built raises an alert. The run of the
    task is launched in the tick that commits its task file, or later when
    no run slot is free (``task_launches``)."""
    latest = {c["contribution_id"]: c for c in contributions.values()}
    for kind, record in out.staged:
        if kind == "contributions":
            latest[record["contribution_id"]] = record
    evidence = dict(snap.evidence)
    evidence.update({r["evidence_id"]: r for kind, r in out.staged if kind == "evidence"})
    digest = task_build.file_digest_reader(
        snap.root, evidence,
        frozenset(r["evidence_id"] for kind, r in out.staged if kind == "evidence"))
    report = []
    for cid in sorted(latest):
        if cid in skip:
            continue
        record = latest[cid]
        with isolation.contribution(cid, "work_task"):
            request = tasks.request_from_active(record)
            if request is None:
                continue
            eid = task_build.evidence_id(request["dedupe_key"])
            if eid in evidence:
                continue
            if task_history.evidence_id(request["dedupe_key"]) not in evidence:
                report.append({"contribution": cid, "work": request["dedupe_key"],
                               "deferred": "the history of the task is not recorded yet"})
                continue
            try:
                task_record = task_build.build(record, evidence, policy=policy, now=now,
                                              file_digest=digest)
            except task_build.TaskFileError as error:
                message = (f"the task file of {request['dedupe_key']} could not be built: "
                           f"{error}; a failure of the pipeline, not of the contribution")
                report.append({"contribution": cid, "work": request["dedupe_key"],
                               "error": str(error)})
                out.report["controller"]["alerts"].append(
                    {"contribution": cid, "alert": message})
                continue
            evidence[eid] = task_record
            out.staged.append(("evidence", task_record))
            report.append({"contribution": cid, "work": request["dedupe_key"],
                           "evidence_id": eid})
    return report


def load_snapshot(root: Path, policy: dict, run: dict | None = None):
    """Load validated lifecycle state relative to an explicit repository root.
    ``run`` is the workflow run recorded on every event the store stages."""

    store = state.StateStore(root, policy, run=run)
    contributions = dict(store.load_all("contributions"))
    return store, Snapshot(
        contributions=contributions,
        consumed={
            value["comment_id"]: value for value in store.load_all("commands").values()
        },
        evidence={
            value["evidence_id"]: value for value in store.load_all("evidence").values()
        },
        audited=audited_observations(store, contributions),
        root=root,
    )


# The states whose observation records each distinct observation once, and
# the verb that records it.
AUDITED_OBSERVATIONS = {"handoff.waiting_upstream_pr": "record_audit_observation",
                        "release_wait.idle": "record_release_incomplete"}


def audited_observations(store, contributions: dict[str, dict]) -> dict[str, set[str]]:
    """The observation keys already recorded, by contribution: from the
    `record_audit_observation` events of the contributions in the locked
    upstream-PR wait, and the `record_release_incomplete` events of those in
    `release_wait.idle`. No event is read when none is in such a state."""
    waiting = {record["contribution_id"]: AUDITED_OBSERVATIONS[engine.state_key(record)]
               for record in contributions.values()
               if engine.state_key(record) in AUDITED_OBSERVATIONS}
    audited: dict[str, set[str]] = {}
    if not waiting:
        return audited
    for event in store.load_all("events").values():
        key = (event.get("details") or {}).get("observation_key")
        if key and event.get("kind") == waiting.get(event.get("contribution_id")):
            audited.setdefault(event["contribution_id"], set()).add(key)
    return audited


def reconcile_snapshot(root: Path, policy: dict) -> Snapshot:
    return load_snapshot(root, policy)[1]


def _publication_outcomes(directory: str | None) -> list[dict]:
    publications = []
    for path in sorted(Path(directory).glob("*/outcome.json")) if directory else []:
        outcome = json.loads(path.read_text())
        task = path.parent / "task.json"
        outcome["task"] = json.loads(task.read_text()) if task.exists() else {}
        worker_run = path.parent / "worker-run-id"
        outcome["worker_run_id"] = (
            worker_run.read_text().strip() if worker_run.exists() else path.parent.name
        )
        artifact_id = path.parent / "artifact-id"
        outcome["publication_artifact_id"] = (
            int(artifact_id.read_text().strip()) if artifact_id.exists() else None
        )
        expires = path.parent / "artifact-expires-at"
        text = expires.read_text().strip() if expires.is_file() else ""
        outcome["publication_artifact_expires_at"] = (
            text if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:.]+(Z|[+-][0-9]{2}:[0-9]{2})",
                                 text) else None)
        # The worker's report (untrusted): the bytes of the file, read as the
        # gate read them, checked again and stored only when a success row
        # folds the Result. A file that cannot be read is named, so that a
        # success fold of a task that carries a history fails loudly.
        outcome.pop("worker_report", None)
        try:
            report = worker_report.read(path.parent / "report.json")
        except (worker_report.ReportError, OSError) as error:
            outcome["worker_report_error"] = f"report.json cannot be read: {error}"
        else:
            if report is not None:
                outcome["worker_report"] = report
        # The series of the attempt (untrusted): kept, bounded, with the
        # report of a Result that pushed nothing.
        outcome.pop("patch_series", None)
        try:
            series = worker_report.read_series(path.parent / "patches.mbox")
        except OSError:
            series = None
        if series is not None:
            outcome["patch_series"] = series
        for name, key in (
            ("plan.json", "plan"),
            ("proposal.json", "proposal"),
            ("result.json", "artifact"),
        ):
            candidate = path.parent / name
            if candidate.exists() and key not in outcome:
                try:
                    outcome[key] = json.loads(candidate.read_text())
                except (json.JSONDecodeError, UnicodeDecodeError, RecursionError):
                    # A deeply nested document is as unusable as a malformed one.
                    pass
        publications.append(outcome)
    return publications


def step(name: str):
    """One step of the tick, logged when it starts and when it ends
    and written in one piece (``collect.step``)."""
    return collect.step(name, LOG, thread=True)


def configure_logging(options: TickOptions) -> None:
    """The log of the tick on stderr, and in ``--log`` when it is named."""
    root = logging.getLogger("porting")
    for handler in list(root.handlers):
        if getattr(handler, "_porting", False):
            root.removeHandler(handler)
            handler.close()
    root.setLevel(logging.DEBUG if options.verbose else logging.INFO)
    root.propagate = False
    form = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stderr)]
    if options.log:
        file = logging.FileHandler(options.log, encoding="utf-8")
        file.setStream(output_sync.Synced(file.stream))
        handlers.append(file)
    for handler in handlers:
        handler.setFormatter(form)
        handler._porting = True
        root.addHandler(handler)


def durable(api: collect.Api, root: Path) -> bool:
    """Whether the state the tick loaded is the state of ``origin/main``:
    the checkout holds no change of ``.state`` and the tree of its ``.state``
    is the one of the tip of ``main``. Only then are the projections of the
    committed state made and the runs of its tasks launched."""
    git = commit.state_commit._git
    try:
        if git(root, "status", "--porcelain", "--", state.STATE_ROOT).stdout.strip():
            return False
        local = git(root, "rev-parse", f"HEAD:{state.STATE_ROOT}").stdout.strip()
        tip = api.get(f"/repos/{CONTROL_REPO}/commits/main") or {}
        tree = api.get(f"/repos/{CONTROL_REPO}/git/trees/{tip['commit']['tree']['sha']}") or {}
    except (collect.CollectError, OSError, KeyError, TypeError, ValueError,
            commit.state_commit.subprocess.CalledProcessError) as error:
        LOG.warning("the state of origin/main could not be compared: %s", error)
        return False
    remote = next((entry.get("sha") for entry in tree.get("tree") or []
                   if entry.get("path") == state.STATE_ROOT), None)
    return bool(local) and local == remote


# --------------------------------------------------------------------------
# One tracking issue

# The tracking issues ticked at once.
ISSUE_THREADS = collect.READ_THREADS
# The run of a task that is no longer requested is read for its late Result
# this long after its task file was recorded.
LATE_RESULTS = timedelta(days=3)


@dataclass(frozen=True)
class Tick:
    """What the thread of every tracking issue reads. Loaded once, never
    changed, but for ``error``: held by the one contribution a tick may pause
    for an unexpected error."""

    options: TickOptions
    policy: dict
    root: Path
    now: datetime
    dry_run: bool
    # The committed state of each tracking issue.
    snapshots: dict[int, Snapshot]
    # The issues that carry the intake label, open or closed.
    labeled: dict[int, dict] = field(default_factory=dict)
    api: collect.Api | None = None
    mint: Callable[[dict, list[str] | None], str] | None = None
    # Whether the committed state is the one of origin/main (``durable``),
    # and then what the projections of every issue share.
    durable: bool = False
    repository: issue_status.Repository | None = None
    pipeline: str | None = None
    scratch: Path | None = None
    error: threading.Lock = field(default_factory=threading.Lock)

    def numbers(self) -> list[int]:
        """The tracking issues to tick: the labeled ones and the tracked ones."""
        return sorted({*self.labeled, *self.snapshots})


def by_issue(snap: Snapshot) -> dict[int, Snapshot]:
    """The committed state of each tracking issue that has any."""
    parts: dict[int, Snapshot] = {}
    issue_of = {}

    def part(number: int) -> Snapshot:
        return parts.setdefault(number, Snapshot({}, {}, {}, {}, snap.root))

    for key, c in snap.contributions.items():
        number = issue_of[c["contribution_id"]] = c["tracking_issue"]["number"]
        part(number).contributions[key] = c
    for key, receipt in snap.consumed.items():
        part(receipt["issue_number"]).consumed[key] = receipt
    for key, item in snap.evidence.items():
        if item["contribution_id"] in issue_of:
            part(issue_of[item["contribution_id"]]).evidence[key] = item
    for cid, keys in snap.audited.items():
        part(issue_of[cid]).audited[cid] = keys
    return parts


def issue_runs(api: collect.Api, snap: Snapshot, now: datetime) -> list[dict]:
    """The planner and worker runs of the tasks of ``snap``: the run of the
    requested task, and the recent ones of other tasks, whose Result is
    recorded as late. Each is read by the run id in its task file; only the run of a requested task without one is looked
    for in the listing of the newest runs."""
    requested = {c["active_task"]["dedupe_key"] for c in snap.contributions.values()
                 if c.get("active_task")}
    runs, unnamed = [], set()
    for task in _committed_tasks(snap):
        key, run_id = task["data"]["dedupe_key"], task.get("run_id")
        if run_id is None:
            unnamed |= {key} & requested
        elif (key in requested
              or now - LATE_RESULTS < datetime.fromisoformat(task["collected_at"])):
            runs.append(collect.task_run(api, run_id))
    if unnamed:
        # Not through ``api``: the listing is of every task.
        live = getattr(api, "live", api)
        runs += [run for run in collect.task_runs(live) if run["name"] in unnamed]
    return [run for run in runs if run is not None]


def read_issue(t: Tick, status: collect.ReadOnce, number: int, snap: Snapshot,
               others: list[dict], directory: Path) -> dict[str, Any]:
    """The first step: read from GitHub everything the tick of the tracking
    issue needs, through ``status``, which keeps it. Returns the inputs of
    ``tick``."""
    records = list(snap.contributions.values())
    known = [t.labeled[number]] if number in t.labeled else []
    intake = [issue for issue in known if issue.get("state") == "open"]
    deleted: set[int] = set()
    tracking = collect.tracking_issues(status, records, known, deleted)
    comments = collect.command_comments(status, [number], t.options.since, deleted)
    owned = {c["upstream"]["full_name"] for c in others if c["phase"] not in lifecycle.TERMINAL}
    inputs: dict[str, Any] = {
        "tracking_issues": tracking, "deleted_issues": frozenset(deleted),
        "issues": intake, "comments": comments,
        "upstream_snapshots": collect.upstream_snapshots(
            status, records, intake, t.policy, comments, snap.consumed, owned),
        "tracked_pulls": collect.tracked_pulls(
            status, records, t.policy, comments, snap.consumed),
        "acceptances": collect.label_acceptances(
            status, intake, INTAKE_LABEL, t.policy["command_authority"]["actor_ids"]),
        "publications": [], "task_runs": None, "run_readings": None}
    # The Results before the branches: a branch read first may miss the push
    # of the Result read after it.
    try:
        runs = issue_runs(status, snap, t.now)
        inventory.collect_publications(
            status, directory, runs,
            {pid for c in records for pid in c.get("processed_results") or []})
        inputs.update(
            publications=_publication_outcomes(str(directory)), task_runs=runs,
            run_readings=task_run_readings(status, snap.contributions, runs,
                                           uncollected_runs(str(directory)),
                                           processed_runs(str(directory))))
    except (collect.CollectError, OSError) as error:
        LOG.warning("issue #%d: its task runs could not be read, so no task is recovered or "
                    "launched in this tick: %s", number, error)
    for record in records:
        if record["phase"] in lifecycle.TERMINAL or number in deleted:
            continue
        observe_ci.read_ahead(status, record, t.policy)
        with contextlib.suppress(collect.CollectError):
            conversation.read(status, record, t.policy["command_authority"]["actor_ids"],
                              now=t.now.isoformat(), issue=tracking.get(number))
    return inputs


def remote_effects(t: Tick, status: collect.ReadOnce, snap: Snapshot, others: list[dict],
                   report: dict) -> Act:
    """The ``act`` of ``tick``: create the fork and the development branch of
    a request, or make the one other effect that is due (``provisioning.run``,
    ``effects.run``), with tokens of the fork organization's App minted just
    before the write that needs each. A fork token that cannot be minted
    fails the tick of the issue, and no other token takes its place. What a
    dry run stopped is reported, never folded."""
    def act(records: list[dict], evidence: dict[str, dict]
            ) -> tuple[dict[str, dict], dict[str, dict]]:
        # What this tick changed is used as it is written: an effect never
        # uses text the state does not hold.
        records = state.normalize_state_text(records)
        evidence = {eid: item if eid in snap.evidence else state.normalize_state_text(item)
                    for eid, item in evidence.items()}
        made = (provisioning.run(t.api, records, t.policy, t.mint, others=others),
                effects.run(t.api, records, evidence, t.policy, t.mint, now=t.now,
                            issue_api=status_ledger.Api(t.api.token), status=status))
        outcomes = [o for part in made for o in part.values()]
        report["dry_run_effects"] = [o for o in outcomes if o.get("status") == "dry_run"]
        if outcomes:
            status.forget()
        return tuple({cid: o for cid, o in part.items() if o.get("status") != "dry_run"}
                     for part in made)
    return act


def launch_tasks(t: Tick, snap: Snapshot, output: TickOutput) -> None:
    """Launch the runs the reconciliation selected (``task_launches``), and
    record the run id of each in its task file."""
    launched, failures = launch.launch_all(t.api.token, output.report["task_launches"])
    recorded, output.report["launched"] = launch.record(snap.evidence, launched)
    output.staged.extend(("evidence", task) for task in recorded)
    output.report["launch_failures"] = failures
    for failure in failures:
        LOG.error("%s", failure)


def record_project_items(snap: Snapshot, projected: list[dict]) -> list[tuple[str, dict]]:
    """Set in the contributions of ``snap`` the project item that the
    projection of each found or added, so later ticks read it by its id. It
    is no part of the lifecycle. Returns the records to save."""
    changed = []
    for (key, record), projection in zip(list(snap.contributions.items()), projected):
        for receipt in (projection.get("issue_status") or {}).get("receipts") or []:
            item, issue = receipt.get("project_item_id"), record["tracking_issue"]
            if item and item != issue.get("project_item_id"):
                record = {**record, "tracking_issue": {**issue, "project_item_id": item}}
                snap.contributions[key] = record
                changed.append(("contributions", record))
    return changed


def record_archived(snap: Snapshot, status: collect.ReadOnce | None
                    ) -> tuple[bool, list[tuple[str, dict]]]:
    """Whether the tracking issue of ``snap`` is archived on the project, read
    before anything else of the issue, or as recorded when ``status`` is
    ``None`` or the item cannot be read. An item the contributions do not name
    is looked for through the issue. Sets `tracking_issue.archived` and
    `tracking_issue.project_item_id` in the contributions of ``snap`` where
    they changed, and returns those as the records to save. Neither is part of
    the lifecycle."""
    records = list(snap.contributions.items())
    if not records:
        return False, []
    archived = any(c["tracking_issue"].get("archived") for _, c in records)
    if status is None:
        return archived, []
    # Every contribution of the issue has the same item.
    record = next((c for _, c in records if c["tracking_issue"].get("project_item_id")),
                  records[0][1])
    api = issue_status.Api(status.token, status)
    try:
        item = (issue_status.read_board_item(api, record)
                or issue_status.find_board_item(api, record) or {})
    except issue_status.StatusError as error:
        LOG.warning("issue #%d: whether it is archived on the project could not be read: %s",
                    record["tracking_issue"]["number"], error)
        return archived, []
    archived = bool(item.get("isArchived"))
    changed = []
    for key, record in records:
        before = record["tracking_issue"]
        issue = {**before, **({"project_item_id": item["id"]} if item.get("id") else {})}
        if bool(before.get("archived")) != archived:
            issue["archived"] = archived
        if issue != before:
            record = {**record, "tracking_issue": issue}
            snap.contributions[key] = record
            changed.append(("contributions", record))
    return archived, changed


def tick_issue(t: Tick, number: int) -> dict[str, Any]:
    """Everything a tick does for one tracking issue, in the thread that
    calls it. Returns its report. For an issue archived on the project it
    reads that and does nothing else. An issue that fails raises, or is
    reported as skipped when GitHub could not be read, and leaves no
    lifecycle change in the checkout."""
    snap = t.snapshots.get(number) or Snapshot({}, {}, {}, {}, t.root)
    others = [c for n, part in t.snapshots.items() if n != number
              for c in part.contributions.values()]
    report: dict[str, Any] = {"written": [], "would_write": []}

    def save(records: list[tuple[str, dict]]) -> None:
        store = state.StateStore(t.root, t.policy, run=state.run_from_env())
        for kind, record in records:
            store.stage(kind, record)
        if t.dry_run:
            report["would_write"].extend(store.pending_writes())
        else:
            report["written"].extend(store.write_staged())

    status = None if t.options.offline else collect.ReadOnce(t.api)
    archived, recorded = record_archived(snap, status)
    if archived:
        LOG.info("issue #%d is archived on the project: nothing is done for it", number)
        save(recorded)
        report["archived_issues"] = [number]
        return report
    if t.options.offline:
        output = tick(None, snap, policy=t.policy, now=t.now, others=others, publications=[],
                      observe=False, run_id=os.environ.get("GITHUB_RUN_ID"),
                      pipeline=t.pipeline, manual=t.options.manual)
    else:
        directory = t.scratch / str(number)
        try:
            inputs = read_issue(t, status, number, snap, others, directory)
        except isolation.COLLECTOR_ERRORS as error:
            LOG.warning("issue #%d is skipped for this tick: %s", number, error)
            report["skipped_issues"] = [{"issue": number, "message": isolation.clean_text(error)}]
            return report
        issue = inputs["tracking_issues"].get(number)
        if t.durable:
            report["projections"] = [
                {"issue": number, **projections.project(t.root, record, status, issue,
                                                        t.repository)}
                for record in snap.contributions.values()]
            recorded += record_project_items(snap, report["projections"])
        output = tick(status, snap, policy=t.policy, now=t.now, others=others,
                      run_id=os.environ.get("GITHUB_RUN_ID"), pipeline=t.pipeline,
                      manual=t.options.manual, durable=t.durable, pypi=status.pypi,
                      act=remote_effects(t, status, snap, others, report), **inputs)
    # A bug of the pipeline may hit every contribution: a tick pauses one for
    # an unexpected error, and the next issue that has one fails instead.
    if counted_errors(snap, output.failures) and not t.error.acquire(blocking=False):
        raise isolation.TickFailure(
            f"issue #{number}: processing failed for more than one contribution in one tick; "
            "this one is not paused and nothing is written for it", tuple(output.failures))
    for failure in output.failures:
        # The traceback stays in the workflow log; state and the tracking
        # issue get the bounded description only.
        LOG.error("contribution not processed in this tick: %s", failure, exc_info=failure)
    if not t.options.offline:
        # Only a task whose task file was committed when the tick started.
        launch_tasks(t, snap, output)
        report["plan_comments"] = projections.recovered_plan_comments(directory, t.api.token)
    # A later record of the same contribution replaces the first.
    save(recorded + output.staged)
    merge_report(report, output.report)
    return report


# --------------------------------------------------------------------------
# The tick


def load(options: TickOptions, policy: dict, scratch: Path) -> Tick:
    """The first step of the tick: what every issue reads. Raises
    ``state.StateError`` for a committed state that is not valid, and
    ``StatusError`` when the labeled issues cannot be listed."""
    dry_run = options.dry_run or bool(policy.get("read_only", True))
    if dry_run and not options.dry_run:
        LOG.info("the policy is read-only: every write is logged and not sent")
    collect.WRITES.clear()
    collect.configure(http_cache=options.http_cache, dry_run=dry_run)
    root = Path(options.root) if options.root else repository_root()
    # The migration job of the controller (``migrate``) runs a one-shot
    # migration of the state in a commit of its own, before this runs: no
    # code reads an earlier shape.
    if migrate.pending(root, policy):
        raise state.StateError("the state awaits a migration: run "
                               "`python -m pipeline migrate --push` first")
    t = Tick(options=options, policy=policy, root=root, now=datetime.now(timezone.utc),
             dry_run=dry_run, snapshots=by_issue(reconcile_snapshot(root, policy)),
             pipeline=pipeline_version(), scratch=scratch)
    if options.offline:
        return t
    api = collect.Api(os.environ["GH_TOKEN"])
    issues = issue_status.Api(api.token)
    is_durable = durable(api, root)
    return replace(
        t, api=api, labeled=issue_status.labeled_issues(issues), durable=is_durable,
        repository=issue_status.read_repository(issues) if is_durable else None,
        # The credentials of the fork organization's App leave the
        # environment before anything else runs.
        mint=tokens.fork_minter())


def run(options: TickOptions) -> int:
    """One tick. Exits 0 when every tracking issue was ticked and what
    changed is committed, a contribution paused for its own error included,
    and 1 otherwise."""
    with tempfile.TemporaryDirectory(prefix="porting-publications-") as scratch:
        with output_sync.synchronized():
            return _run(options, Path(options.publications or scratch))


def _run(options: TickOptions, scratch: Path) -> int:
    configure_logging(options)
    if not options.offline and not os.environ.get("GH_TOKEN"):
        print("GH_TOKEN is required: the tick reads and writes GitHub with it "
              "(`export GH_TOKEN=$(gh auth token)` locally)", file=sys.stderr)
        return 1
    # 1. Load the policy and the ledger.
    try:
        with step("load the policy and the state"):
            t = load(options, load_policy(), scratch)
    except (state.StateError, issue_status.StatusError) as error:
        print(f"the tick did not start: {error}", file=sys.stderr)
        return 1

    # 2. Tick every tracking issue, each in one thread.
    failed: list[int] = []

    def one(number: int) -> dict:
        with output_sync.grouped():  # the error of the issue is part of its output
            try:
                with step(f"tracking issue #{number}"):
                    return tick_issue(t, number)
            except Exception as error:  # the other issues go on
                failed.append(number)
                LOG.exception("issue #%d failed", number)
                print(f"::error title=Issue {number}::the tick of the issue failed and changed "
                      f"nothing: {isolation.clean_text(error)}", file=sys.stderr)
                return {"failed_issues": [number]}

    content = new_report()
    content["controller"] = decide.new_report(t.policy, t.now.isoformat())
    content.update(durable=t.durable, dry_run=t.dry_run, written=[], would_write=[])
    with ThreadPoolExecutor(max_workers=ISSUE_THREADS, thread_name_prefix="issue") as pool:
        for part in pool.map(one, t.numbers()):
            merge_report(content, part)

    # 3. Commit the changed files and push them.
    code = 1 if failed else 0
    if not t.dry_run and not options.offline:
        try:
            sha = commit.commit(t.root, t.policy, f"porting-agent: reconcile state "
                                f"({run_label()})", commit.identity(t.api))
            content["state_commit"] = sha
            if sha and options.push:
                # The commit that landed: the state commit, or the same
                # change rebased on a main that moved.
                content["state_commit"] = commit.push(t.root, t.policy)
                content["pushed"] = True
        except (commit.CommitError, collect.CollectError, OSError,
                commit.state_commit.subprocess.CalledProcessError) as error:
            # Nothing is pushed, and the next tick computes the state again:
            # from the checkout's own commit, or from main when the push
            # dropped it.
            print(f"::error::the state commit of the tick failed: {error}", file=sys.stderr)
            content["state_commit_error"] = str(error)[:500]
            code = 1
    publish_report(options, content)
    return code


def publish_report(options: TickOptions, content: dict) -> None:
    content["writes"] = list(collect.WRITES)
    content["http_cache"] = collect.http_cache_report()
    LOG.info("%s", collect.http_summary())
    text = report.write(content, options.report)
    if not options.report:
        print(text)
    report.step_summary(content)
    # A processing error is charged to one contribution and the tick goes
    # on, so the run succeeds. The annotation keeps a pipeline bug visible
    # on the workflow run. It goes to stdout unless the report does.
    for line in report.processing_error_annotations(content) + report.held_annotations(content):
        print(line, file=sys.stdout if options.report else sys.stderr)


def run_label(environ=os.environ) -> str:
    """How the state commit names the run that made it."""
    run = environ.get("GITHUB_RUN_ID")
    return f"run {run}" if run else "local tick"
