# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The projections of the committed state onto one tracking issue.

They run once the issue was read, on the state that is already on
``origin/main`` (``durable``): the completion reactions of the command
receipts (``command_reactions``), the lifecycle entries of the events
(``status_ledger``), the status, labels, links footer and project status of
the tracking issue (``issue_status``), and the replies to rejected
commands (``command_feedback``). Each scans the committed state and is
idempotent by its hidden markers, so a projection that fails is made again
by the next tick; a failure never stops the tick.

The plan comment of a planning Result the collection recovered
(``recovered-planning``) is posted in the tick that collected it
(``recovered_plan_comments``), since a later tick does not download that
artifact again; it is found again by its marker.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from pipeline import (
    collect,
    command_feedback,
    command_reactions,
    github_status,
    issue_status,
    status_ledger,
)
from pipeline.common import CONTROL_REPO
from scripts import plan_comment

LOG = logging.getLogger("porting.controller.projections")
COMMENT_AUTHOR = "riseproject-dev[bot]"


def run_url(environ=os.environ) -> str:
    """The page of the run that makes the projections."""
    run = environ.get("GITHUB_RUN_ID")
    if run:
        server = environ.get("GITHUB_SERVER_URL", "https://github.com")
        return f"{server}/{environ.get('GITHUB_REPOSITORY', CONTROL_REPO)}/actions/runs/{run}"
    return f"https://github.com/{CONTROL_REPO}/actions/workflows/controller.yml"


def _guarded(name: str, call) -> dict:
    try:
        return {"receipts": call()}
    except collect.DryRun as error:
        # A dry run stops the projection at its first write.
        return {"dry_run": str(error)}
    except Exception as error:  # a projection never stops the tick
        LOG.error("the projection %s failed; the next tick makes it again: %s: %s",
                  name, type(error).__name__, error)
        return {"failed": f"{type(error).__name__}: {error}"[:500]}


def project(root: Path, record: dict, status: github_status.Status, issue: dict | None,
            repository: issue_status.Repository,
            board_item: dict | issue_status.StatusError | None) -> dict[str, dict]:
    """Every projection of the committed state of ``record`` onto its
    tracking issue ``issue``, in order. What the tick read already
    (``status``, ``board_item``) is not read again."""
    url, token, number = run_url(), status.token, record["tracking_issue"]["number"]
    return {
        "command_reactions": _guarded("command_reactions", lambda: command_reactions.publish(
            root, token, issue=number, reader=status)),
        "status_ledger": _guarded("status_ledger", lambda: status_ledger.publish(
            root, {"written": []}, token, url, contribution=record["contribution_id"],
            reader=status)),
        "issue_status": _guarded("issue_status", lambda: issue_status.project(
            root, issue_status.Api(token), emit=lambda text: LOG.warning("%s", text),
            records=[record], repository=repository, listed={number: dict(issue)} if issue else {},
            items={number: board_item})),
        "command_feedback": _guarded("command_feedback", lambda: command_feedback.publish(
            root, token, issue=number, reader=status)),
    }


def recovered_plan_comments(publications: Path | None, token: str) -> list[dict]:
    """The plan comment of every planning Result the collection of this tick
    recovered (a ``recovered-planning`` marker beside its files)."""
    receipts = []
    for marker in sorted(publications.glob("*/recovered-planning")) if publications else []:
        directory = marker.parent
        try:
            values = [json.loads((directory / f"{name}.json").read_text())
                      for name in ("plan", "proposal", "task", "result")]
            receipt = plan_comment.publish(*values, token, os.environ.get("GITHUB_RUN_ID") or "1",
                                           COMMENT_AUTHOR)
        except collect.DryRun as error:
            receipt = {"run": directory.name, "dry_run": str(error)}
        except Exception as error:  # the next collection of the Result posts it
            LOG.error("the plan comment of run %s failed: %s: %s", directory.name,
                      type(error).__name__, error)
            receipt = {"run": directory.name, "failed": f"{type(error).__name__}: {error}"[:500]}
        receipts.append(receipt)
    return receipts
