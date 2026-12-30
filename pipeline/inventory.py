# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The collection of the planner and worker Results of one tracking issue.

The Result of a planner or worker run is its ``porting-publication``
artifact. ``collect_publications`` takes the runs of the tasks of one
contribution (their ids are in its task files), downloads and checks each
artifact the record does not hold yet, and writes what it collected into a
directory, one subdirectory per run, with the files the reconciler reads
(``tick._publication_outcomes``, ``tick.uncollected_runs``,
``tick.processed_runs``):

* ``<run>/``: the files of the artifact, ``artifact-id`` and
  ``artifact-expires-at``;
* ``.uncollected``: ``<run> <reason>`` for what could not be collected
  (``ambiguous``, ``download_failed``, ``rejected``);
* ``.processed``: ``<run> <artifact id>`` for an artifact the record already
  holds in ``processed_results``, which is neither downloaded nor checked
  again.
"""

from __future__ import annotations

import io
import json
import logging
import shutil
import zipfile
from datetime import datetime, timedelta
from pathlib import Path, PurePosixPath

from pipeline import collect, planning_recovery, worker_recovery
from pipeline.common import CONTROL_REPO

LOG = logging.getLogger("porting.controller.inventory")

ARTIFACT = "porting-publication"
# GitHub can list the artifact of a run minutes after the run ended: a run
# without one is asked again until this long after its end.
LISTING_LAG = timedelta(hours=1)
# The bound of one downloaded artifact.
MAX_ARTIFACT_BYTES = 64 * 1024 * 1024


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


def _artifacts(api: collect.Api, run: str) -> list[dict]:
    """The unexpired publication artifacts of ``run``."""
    return [a for a in api.paginate(
                f"/repos/{CONTROL_REPO}/actions/runs/{run}/artifacts?per_page=100",
                key="artifacts", max_pages=2)
            if isinstance(a, dict) and a.get("name") == ARTIFACT and not a.get("expired")]


def _ended_long_ago(run: dict, now: datetime) -> bool:
    try:
        ended = datetime.fromisoformat(str(run.get("updated_at")).replace("Z", "+00:00"))
    except ValueError:
        return False
    return now - ended >= LISTING_LAG


def collect_publications(api: collect.Api, directory: Path, runs: list[dict],
                         processed: set[int], now: datetime) -> set[str]:
    """Collect the Results of ``runs`` (``collect.task_run``) into
    ``directory`` (see the module). ``processed`` are the artifact ids the
    record holds. Returns the ids of the runs that are settled: they ended,
    and no later tick can find a Result in them that was not taken."""
    directory.mkdir(parents=True, exist_ok=True)
    uncollected: list[str] = []
    done: list[str] = []
    settled: set[str] = set()
    for item in runs:
        run, ended = item["id"], item.get("status") == "completed"
        try:
            mine = _artifacts(api, run)
        except (collect.CollectError, OSError) as error:
            LOG.warning("the artifacts of run %s could not be listed: %s", run, error)
            continue
        if not mine:
            if ended and _ended_long_ago(item, now):
                settled.add(run)
            continue
        if len(mine) > 1:
            LOG.warning("expected one publication artifact for %s", run)
            uncollected.append(f"{run} ambiguous")
            if ended:
                settled.add(run)
            continue
        artifact = int(mine[0]["id"])
        if artifact in processed:
            done.append(f"{run} {artifact}")
            if ended:
                settled.add(run)
            continue
        target = directory / run
        try:
            data = api.get_bytes(f"/repos/{CONTROL_REPO}/actions/artifacts/{artifact}/zip",
                                 max_bytes=MAX_ARTIFACT_BYTES)
            extract(data, target)
        except (collect.CollectError, OSError, zipfile.BadZipFile, ValueError) as error:
            LOG.warning("the publication artifact of %s could not be downloaded: %s", run, error)
            shutil.rmtree(target, ignore_errors=True)
            uncollected.append(f"{run} download_failed")
            continue
        (target / "artifact-id").write_text(str(artifact))
        # When GitHub deletes the artifact: a rewrite expires with it.
        (target / "artifact-expires-at").write_text(str(mine[0].get("expires_at") or ""))
        why = _verify(target, run)
        if why:
            LOG.warning("publication of %s rejected: %s", run, why)
            shutil.rmtree(target, ignore_errors=True)
            uncollected.append(f"{run} rejected")
    for name, lines in ((".uncollected", uncollected), (".processed", done)):
        if lines:
            (directory / name).write_text("".join(f"{line}\n" for line in lines))
    return settled
