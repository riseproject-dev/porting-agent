# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The collection of the planner and worker Results of a tick.

The Result of a planner or worker run is its ``porting-publication``
artifact. ``collect_publications`` finds the runs that have one, downloads
and checks each artifact a record does not hold yet, and writes what it
collected into a directory, one subdirectory per run, with the files the
reconciler reads (``reconcile._publication_outcomes``,
``reconcile.publication_collection``, ``reconcile.processed_runs``):

* ``<run>/``: the files of the artifact, ``artifact-id`` and
  ``artifact-expires-at``;
* ``.uncollected``: ``<run> <reason>`` for what could not be collected
  (``ambiguous``, ``download_failed``, ``rejected``);
* ``.processed``: ``<run> <artifact id>`` for an artifact a record already
  holds in ``processed_results``, which is neither downloaded nor checked
  again;
* ``.inventory`` and ``.listed-at``: the runs listed and when the listing
  started, only when every listing was read.

GitHub's run listings lag behind the state of a run by minutes, and a
completed run can have uploaded its artifact without showing in them: the
runs come from the listing of the newest 100 runs of each workflow and from
the repository's artifact index, and an indexed run that no listing holds is
added after one direct read shows it is a run of a planner or worker lock of
this repository (at most ``MAX_RUN_READS``, newest artifact first).
"""

from __future__ import annotations

import io
import json
import logging
import re
import shutil
import zipfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from pipeline import collect, planning_recovery, worker_recovery
from pipeline.common import CONTROL_REPO

LOG = logging.getLogger("porting.controller.inventory")

ARTIFACT = "porting-publication"
WORKFLOWS = ("planner.lock.yml", "worker.lock.yml")
# The artifact index is read over at most this many pages of 100.
INDEX_PAGES = 5
# At most this many indexed runs that no listing holds are read directly.
MAX_RUN_READS = 20
# The bound of one downloaded artifact.
MAX_ARTIFACT_BYTES = 64 * 1024 * 1024
_RUN = re.compile(r"[1-9][0-9]{0,19}")


class Unavailable(Exception):
    """A listing the inventory needs could not be read."""


def artifact_index(api: collect.Api, name: str = ARTIFACT) -> list[tuple[str, str, str]]:
    """The non-expired artifacts of this repository named ``name``, newest
    first: ``(run id, artifact id, expires_at)``. One paginated listing of
    the repository replaces a listing per run."""
    found = []
    for page in range(1, INDEX_PAGES + 1):
        body = api.get(f"/repos/{CONTROL_REPO}/actions/artifacts?name={name}"
                       f"&per_page=100&page={page}") or {}
        artifacts = body.get("artifacts") or []
        for artifact in artifacts:
            if artifact.get("expired"):
                continue
            run = str((artifact.get("workflow_run") or {}).get("id") or "")
            found.append((run, str(artifact.get("id")), str(artifact.get("expires_at") or "")))
        if len(artifacts) != 100:
            break
    return found


def workflow_runs(api: collect.Api, workflow: str) -> list[str]:
    """The ids of the newest 100 runs of ``workflow``."""
    body = api.get(f"/repos/{CONTROL_REPO}/actions/workflows/{workflow}/runs?per_page=100") or {}
    return [str(run["id"]) for run in body.get("workflow_runs") or []]


def indexed_runs(api: collect.Api, index: list[tuple[str, str, str]], skip: set[str]
                 ) -> tuple[list[dict], bool]:
    """The runs behind ``index`` that ``skip`` does not hold, read from the
    run itself and not from a listing: the newest artifact of each run first,
    at most ``MAX_RUN_READS`` runs. A run of another repository (or of a fork
    that is gone) is left out. Returns the runs and whether every read
    succeeded."""
    newest: dict[str, tuple[str, str]] = {}
    for run, artifact, expires in sorted(index, key=lambda item: -int(item[1] or 0)):
        newest.setdefault(run, (artifact, expires))
    found, complete, reads = [], True, 0
    for run, (artifact, expires) in newest.items():
        if not run or run in skip:
            continue
        if reads >= MAX_RUN_READS:
            break
        reads += 1
        try:
            body = api.get(f"/repos/{CONTROL_REPO}/actions/runs/{run}") or {}
        except (collect.CollectError, OSError) as error:
            LOG.warning("run %s could not be read: %s", run, error)
            complete = False
            continue
        if str(body.get("id")) != run \
                or (body.get("repository") or {}).get("full_name") != CONTROL_REPO \
                or (body.get("head_repository") or {}).get("full_name") != CONTROL_REPO:
            continue
        found.append({"run": run, "artifact": artifact, "expires": expires,
                      "path": body.get("path"), "status": body.get("status")})
    return found, complete


def extract(data: bytes, directory: Path) -> None:
    """Every file of the artifact ``data`` into ``directory``, by its base
    name: no path of the archive leaves the directory."""
    directory.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        for member in archive.infolist():
            if member.is_dir():
                continue
            name = PurePosixPath(member.filename.replace("\\", "/")).name
            if not name or name in (".", ".."):
                continue
            (directory / name).write_bytes(archive.read(member))


def _task(directory: Path) -> str | None:
    try:
        value = json.loads((directory / "task.json").read_text())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return value.get("task") if isinstance(value, dict) else None


def _verify(directory: Path, run: str) -> str | None:
    """Check the artifact of ``run`` in ``directory`` by the trusted
    recoveries: ``None`` when it is collected, or why it is rejected."""
    task = _task(directory)
    # A planner or worker artifact is the Result of its own run.
    (directory / "worker-run-id").unlink(missing_ok=True)
    has = {name: (directory / name).is_file()
           for name in ("outcome.json", "result.json", "proposal.json", "plan.json")}
    if not has["outcome.json"]:
        if not (task == "planning" and has["result.json"] and has["proposal.json"]
                and has["plan.json"]):
            return "incomplete publication"
        try:
            planning_recovery.recover(directory, run)
        except Exception as error:  # any failure rejects the artifact
            return f"trusted planning recovery rejected it: {error}"
    if task != "planning" and (directory / "outcome.json").is_file() \
            and has["proposal.json"] and has["result.json"]:
        try:
            worker_recovery.normalize(directory, run)
        except Exception as error:  # any failure rejects the artifact
            return f"trusted worker recovery rejected it: {error}"
    return None


def collect_publications(api: collect.Api, directory: Path, contributions,
                         now: datetime | None = None) -> None:
    """Collect the Results of the planner and worker runs into
    ``directory`` (see the module)."""
    directory.mkdir(parents=True, exist_ok=True)
    processed = {str(pid) for record in contributions
                 for pid in record.get("processed_results") or []}
    uncollected: list[str] = []
    done: list[str] = []
    listed = True
    started = (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        index = artifact_index(api)
    except (collect.CollectError, OSError) as error:
        LOG.warning("publication artifact index unavailable this tick: %s", error)
        index, listed = [], False
    runs: dict[str, list[str]] = {}
    for workflow in WORKFLOWS:
        try:
            runs[workflow] = workflow_runs(api, workflow)
        except (collect.CollectError, OSError) as error:
            LOG.warning("%s run inventory unavailable this tick: %s", workflow, error)
            runs[workflow], listed = [], False
    found, complete = indexed_runs(api, index, {run for ids in runs.values() for run in ids})
    if not complete:
        LOG.warning("some indexed publication runs could not be read this tick")
        listed = False
    for run in found:
        path = run["path"] or ""
        for workflow in WORKFLOWS:
            if path == f".github/workflows/{workflow}":
                runs[workflow].append(run["run"])
    inventory: list[str] = []
    for workflow in WORKFLOWS:
        inventory.extend(runs[workflow])
        for run in runs[workflow]:
            if not _RUN.fullmatch(run):
                continue
            mine = [(artifact, expires) for indexed, artifact, expires in index if indexed == run]
            if not mine:
                continue
            if len(mine) > 1:
                LOG.warning("expected one publication artifact for %s", run)
                uncollected.append(f"{run} ambiguous")
                continue
            artifact, expires = mine[0]
            if artifact in processed:
                done.append(f"{run} {artifact}")
                continue
            target = directory / run
            try:
                data = api.get_bytes(f"/repos/{CONTROL_REPO}/actions/artifacts/{artifact}/zip",
                                     max_bytes=MAX_ARTIFACT_BYTES)
                extract(data, target)
            except (collect.CollectError, OSError, zipfile.BadZipFile, ValueError) as error:
                LOG.warning("the publication artifact of %s could not be downloaded: %s",
                            run, error)
                shutil.rmtree(target, ignore_errors=True)
                uncollected.append(f"{run} download_failed")
                continue
            (target / "artifact-id").write_text(artifact)
            # When GitHub deletes the artifact: a rewrite expires with it.
            (target / "artifact-expires-at").write_text(expires)
            why = _verify(target, run)
            if why:
                LOG.warning("publication of %s rejected: %s", run, why)
                shutil.rmtree(target, ignore_errors=True)
                uncollected.append(f"{run} rejected")
    for name, lines in ((".uncollected", uncollected), (".processed", done)):
        if lines:
            (directory / name).write_text("".join(f"{line}\n" for line in lines))
    # An inventory missing a run listing is not an inventory.
    if listed:
        (directory / ".inventory").write_text("".join(f"{run}\n" for run in inventory))
        (directory / ".listed-at").write_text(f"{started}\n")
