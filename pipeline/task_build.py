# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The task file of one task: everything its agent and its trusted jobs need.

The controller commits the whole content of a requested task as one
``task`` evidence file (``.state/evidence/task-<hex>.json``,
addressed by an id derived from the task id, as the history of the task is), in the same
state commit that records the task and its history. The run of the task is
launched with the task id and the evidence id of this file as its dispatch
inputs, and every reader resolves the file with ``task_file`` (standard
library only) at the commit the run runs.

The file holds ``tasks.task_data`` of the request. The plan, the report and
the history it names are references (path, SHA-256, evidence id) without the
commit, which a file cannot name: the reader takes it from the commit the run
runs, and evidence is never removed, so that commit holds them.

Evidence is append-only: a task file is never removed, like the history.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Callable

from pipeline import schemas, task_history, tasks, worker_report
from pipeline.common import STATE_ROOT, canonical_json, safe_id
from scripts import task_file

KIND = "task"


class TaskFileError(ValueError):
    """The content of the task cannot be built as a task file."""


def evidence_id(dedupe_key: str) -> str:
    """The id of the task file of the task ``dedupe_key``: derived from the
    task id, like the id of its history."""
    return task_file.evidence_id(dedupe_key)


def path(eid: str) -> str:
    return f"{STATE_ROOT}/evidence/{safe_id(eid)}.json"


def file_bytes(record: dict) -> bytes:
    """The bytes of ``record`` as the state store writes them."""
    from pipeline import state

    return canonical_json(state.normalize_state_text(record)).encode("utf-8")


def file_digest_reader(root: Path | None, evidence: dict[str, dict],
                       staged: frozenset[str] = frozenset()) -> Callable[[str], str]:
    """The SHA-256 of the committed file of an evidence record: of the bytes
    the store writes for the record when it is staged in this tick
    (``staged``, evidence ids: a file of the checkout under the same id is
    replaced by it), else of the file under ``root`` when it is there, else
    of the bytes the store writes for the record."""
    def digest(eid: str) -> str:
        if root is not None and eid not in staged:
            file = root / path(eid)
            if file.is_file():
                return hashlib.sha256(file.read_bytes()).hexdigest()
        if eid not in evidence:
            raise TaskFileError(f"the evidence {eid} is not committed")
        return hashlib.sha256(file_bytes(evidence[eid])).hexdigest()
    return digest


def _reference(eid: str, digest: Callable[[str], str]) -> dict:
    return {"path": path(eid), "sha256": digest(eid)}


def build_data(record: dict, evidence: dict[str, dict], *,
               file_digest: Callable[[str], str]) -> dict:
    """The content of the task the record requests (``active_task``), from the
    committed ``evidence`` and the record: the content of its task file.
    Raises ``TaskFileError`` when it cannot be built."""
    request = tasks.request_from_active(record)
    if request is None:
        raise TaskFileError("the record requests no task to dispatch")
    if not record["upstream"].get("repository_id") or not record["upstream"].get("base_sha"):
        raise TaskFileError("the upstream identity or base is not bound")
    if not (record["active_task"].get("tracking_issue") or {}).get("url"):
        raise TaskFileError("the task carries no frozen tracking-issue description")
    history_id = task_history.evidence_id(request["dedupe_key"])
    if history_id not in evidence:
        raise TaskFileError("the history of the task is not recorded")
    try:
        allowed_paths, context = tasks.payload_inputs(
            request, record, evidence,
            plan_reference=lambda eid: _reference(eid, file_digest))
        context["history"] = dict(_reference(history_id, file_digest), evidence_id=history_id)
        data = tasks.task_data(request, record, allowed_paths=allowed_paths, context=context)
    except (KeyError, TypeError, ValueError) as error:
        raise TaskFileError(str(error)[:300]) from error
    try:
        schemas.validate("task", data)
    except schemas.SchemaError as error:
        raise TaskFileError(str(error)[:300]) from error
    return data


def build(record: dict, evidence: dict[str, dict], *, policy: dict, now: str,
          file_digest: Callable[[str], str]) -> dict:
    """The ``task`` evidence of the task the record requests, as the state
    store stages it."""
    data = build_data(record, evidence, file_digest=file_digest)
    dedupe_key = data["dedupe_key"]
    task_record = {
        "schema_version": 1, "evidence_id": evidence_id(dedupe_key),
        "contribution_id": record["contribution_id"], "kind": KIND,
        "policy_version": policy.get("policy_version", "unknown"), "collected_at": now,
        "summary": f"Task file of the {data['task']} task {dedupe_key}",
        "data": data,
        "digests": {"task_id": hashlib.sha256(dedupe_key.encode()).hexdigest()},
    }
    try:
        task_record = worker_report.scrub(task_record)
        schemas.validate("evidence", task_record)
    except (ValueError, schemas.SchemaError) as error:
        raise TaskFileError(str(error)[:300]) from error
    return task_record


def dry_run(record: dict, evidence: dict[str, dict]) -> str | None:
    """Why the content of the task ``record`` requests cannot be built, or
    ``None`` when it can: the controller asks before it allocates the task,
    with the history it would record in the same commit (the task names
    it only by reference), and the task run recovery asks for a task that
    was allocated without."""
    request = tasks.request_from_active(record)
    if request is None:
        return None
    history_id = task_history.evidence_id(request["dedupe_key"])
    if history_id not in evidence:
        evidence = dict(evidence, **{history_id: {"evidence_id": history_id}})
    try:
        build_data(record, evidence, file_digest=lambda eid: "0" * 64)
    except TaskFileError as error:
        return str(error)
    return None
