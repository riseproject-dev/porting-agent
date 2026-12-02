# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Project the lifecycle of every contribution onto the status and the labels
of its tracking issue.

The status (GitHub issue statuses, a public preview) and the labels are a
view of the lifecycle table, never an input of it: every tick compares the
status and the labels of each tracking issue with the ones the contribution's
state maps to, and writes the difference ("lifecycle wins"). GitHub also moves
statuses by itself (a linked pull request, an assignee), and a human may move
one: the next tick corrects it. A status write can close or reopen the issue
(`Done` and `Not planned` close it, an open status on a closed issue reopens
it); the rest of the pipeline reads a closed tracking issue like an open one.

The writes are effects of the trusted controller job, run after the state
commit with the control App's issue token. They are best effort and never
block the lifecycle: a failed write is retried by the next tick and reported
as a warning.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from pathlib import Path

import intake
import lifecycle
import state
from common import ABANDONED_LABEL, CONTROL_REPO, INTAKE_LABEL, PARKED_LABEL

# The API version the `status` field of an issue needs; the other clients
# of the pipeline pin 2022-11-28.
API_VERSION = "2026-03-10"

TODO, IN_PROGRESS, IN_REVIEW, DONE, NOT_PLANNED = (
    "Todo", "In progress", "In review", "Done", "Not planned")
# The category GitHub gives each status name. Matching is on the category,
# and on the name only for `started`, which `In progress` and `In review`
# share.
CATEGORIES = {
    "Backlog": "backlog", TODO: "planned", IN_PROGRESS: "started", IN_REVIEW: "started",
    DONE: "completed", NOT_PLANNED: "not_planned", "Duplicate": "duplicate",
}

# Issues of the control repository read per tick: pages of 100 of the labeled
# issues, open or closed.
LIST_PAGES = 10
# Direct reads per tick of the issues the list did not show (the intake label
# removed, a list entry without a status).
DIRECT_READS = 20


class StatusError(Exception):
    def __init__(self, message: str, code: int | None = None):
        super().__init__(message)
        self.code = code


# --------------------------------------------------------------------------
# The mapping


def status_of_state(key: str) -> str | None:
    """The status the lifecycle state ``key`` maps to; ``None`` keeps the
    current one. Every state of the table has an answer, so a state added to
    the table without one fails here and in the tests."""
    state_ = lifecycle.LIFECYCLE[key]
    phase, activity = key.split(".", 1)
    if state_.kind == "human_wait":
        return None                      # what the human must do is on the issue
    match phase:
        case "queued":
            return IN_PROGRESS if activity == "provisioning" else TODO
        case "planning":
            return TODO if activity == "idle" else IN_PROGRESS
        case "development":
            return IN_PROGRESS
        case "handoff":
            # The development PR is the active one until the upstream PR is
            # open; the package is posted and the human opens the PR from it.
            return IN_REVIEW if key == "handoff.waiting_upstream_pr" else IN_PROGRESS
        case "upstream_review":
            return IN_REVIEW
        case "release_wait":
            return DONE
        case "parked" | "closed":
            return NOT_PLANNED
        case "released":
            return None
    raise KeyError(f"the phase {phase!r} has no tracking issue status")


def labels_of_state(key: str) -> frozenset[str]:
    """The labels beyond the intake label that state carries."""
    phase = key.split(".", 1)[0]
    return frozenset({PARKED_LABEL} if phase == "parked"
                     else {ABANDONED_LABEL} if phase == "closed" else ())


STATE_STATUS = {key: status_of_state(key) for key in lifecycle.LIFECYCLE}

# The status of a phase that is still in progress, for a wait that keeps its
# current status (`status_of_state` is ``None``) when the issue is closed: a
# contribution that left `parked` (or any other closed status) for a wait of a
# human is not finished. The status it is given reopens the issue.
ACTIVE_STATUS = {"queued": TODO, "planning": IN_PROGRESS,
                 "development": IN_PROGRESS, "handoff": IN_PROGRESS,
                 "upstream_review": IN_REVIEW}
# The categories of a closed issue.
CLOSED_CATEGORIES = ("completed", "not_planned", "duplicate")


def reopening(record: dict, current: dict | None) -> str | None:
    """The status that reopens the tracking issue of a record whose state keeps
    the current status, when that status closes the issue: a record in a wait
    of a phase in progress that is not paused. ``None`` keeps the status."""
    if record.get("paused") or not isinstance(current, dict) \
            or current.get("category") not in CLOSED_CATEGORIES:
        return None
    return ACTIVE_STATUS.get(record["phase"])


def desired(record: dict) -> tuple[str | None, frozenset[str]]:
    """The status and the labels a record maps to. A paused contribution keeps
    its status; its labels follow its phase."""
    key = f"{record['phase']}.{record['activity']}"
    status = None if record.get("paused") else STATE_STATUS[key]
    return status, labels_of_state(key)


def matches(current: dict | None, status: str) -> bool:
    if not isinstance(current, dict):
        return False
    if current.get("category") != CATEGORIES[status]:
        return False
    if CATEGORIES[status] == "started":
        return str(current.get("name", "")).casefold() == status.casefold()
    return True


# --------------------------------------------------------------------------
# GitHub


class Api:
    def __init__(self, token: str):
        if not token:
            raise StatusError("App issue token required")
        self.token = token

    def request(self, method: str, path: str, body: dict | None = None):
        base = f"/repos/{CONTROL_REPO}/"
        if method not in ("GET", "POST", "PATCH", "DELETE") or ".." in path \
                or not (path.startswith(base + "issues") or path == base + "planning-statuses"):
            raise StatusError("invalid status API request")
        req = urllib.request.Request(
            "https://api.github.com" + path, method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json",
                     "Content-Type": "application/json", "X-GitHub-Api-Version": API_VERSION})
        try:
            with urllib.request.urlopen(req, timeout=30) as response:
                raw = response.read(2 * 1024 * 1024 + 1)
        except urllib.error.HTTPError as exc:
            raise StatusError(f"HTTP {exc.code}", exc.code) from None
        except (urllib.error.URLError, OSError) as exc:
            raise StatusError(f"unreachable: {type(exc).__name__}") from None
        if len(raw) > 2 * 1024 * 1024:
            raise StatusError("oversized response")
        return json.loads(raw) if raw else None


def preview_statuses(api) -> list[str] | None:
    """The status names of the repository, or ``None`` when it is not in the
    preview (404)."""
    try:
        listing = api.request("GET", f"/repos/{CONTROL_REPO}/planning-statuses")
    except StatusError as error:
        if error.code == 404:
            return None
        raise
    if not isinstance(listing, list):
        raise StatusError("the status listing is malformed")
    return [str(item.get("name")) for item in listing if isinstance(item, dict)]


def labeled_issues(api) -> dict[int, dict]:
    """The issues that carry the intake label, open or closed, by number."""
    out: dict[int, dict] = {}
    for page in range(1, LIST_PAGES + 1):
        batch = api.request(
            "GET", f"/repos/{CONTROL_REPO}/issues?state=all&labels={INTAKE_LABEL}"
                   f"&per_page=100&page={page}")
        if not isinstance(batch, list):
            raise StatusError("the issue listing is malformed")
        out.update({i["number"]: i for i in batch
                    if isinstance(i, dict) and "pull_request" not in i})
        if len(batch) < 100:
            break
    return out


def label_names(issue: dict) -> set[str]:
    return {(label.get("name") if isinstance(label, dict) else label)
            for label in issue.get("labels") or []}


# --------------------------------------------------------------------------
# The tick


def tracking_records(root: Path) -> list[dict]:
    """One record per tracking issue: the one its commands apply to."""
    records = []
    for path in sorted((root / ".state/contributions").glob("*.json")):
        if path.is_file() and not path.is_symlink():
            records.append(state.migrate_names("contributions", json.loads(path.read_text()))[0])
    chosen = {}
    for number in {r["tracking_issue"]["number"] for r in records}:
        chosen[number] = intake.contribution_for_issue(records, number)
    return [chosen[n] for n in sorted(chosen)]


def _annotation(message: str) -> str:
    text = message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    return f"::warning title=Issue status::{text}"


def project(root: Path, api, *, emit=print) -> list[dict]:
    """Bring the status and the labels of every tracking issue to the ones its
    contribution maps to. Returns one receipt per issue."""
    records = tracking_records(root)
    receipts: list[dict] = []

    def warn(message: str) -> None:
        emit(_annotation(message))

    # The statuses the repository offers; none when it is not in the preview.
    names: list[str] | None = None
    preview = True
    try:
        names = preview_statuses(api)
        if names is None:
            preview = False
            warn("the repository is not in the issue status preview: statuses are not set this tick")
    except StatusError as error:
        preview = False
        warn(f"the issue statuses could not be listed ({error}): statuses are not set this tick")
    try:
        listed = labeled_issues(api)
    except StatusError as error:
        warn(f"the tracking issues could not be listed ({error}); retried next tick")
        return [{"issue": r["tracking_issue"]["number"], "contribution": r["contribution_id"],
                 "result": "unread"} for r in records]
    direct = 0
    for record in records:
        number = record["tracking_issue"]["number"]
        cid = record["contribution_id"]
        status, labels = desired(record)
        receipt = {"issue": number, "contribution": cid, "desired_status": status,
                   "desired_labels": sorted(labels)}
        receipts.append(receipt)
        try:
            issue = listed.get(number)
            # An issue the listing does not show, or shows without a status
            # field, is read directly, a bounded number per tick.
            if issue is None or ("status" not in issue and preview and status):
                if direct >= DIRECT_READS:
                    receipt["result"] = "deferred"
                    continue
                direct += 1
                try:
                    issue = api.request("GET", f"/repos/{CONTROL_REPO}/issues/{number}")
                except StatusError as error:
                    if error.code not in (404, 410):
                        raise
                    # Deleted by its owner: nothing is written to it.
                    receipt["result"] = "issue_deleted"
                    continue
            if not isinstance(issue, dict):
                raise StatusError("the issue is malformed")
            have = label_names(issue)
            add = sorted(labels - have)
            remove = sorted(({PARKED_LABEL, ABANDONED_LABEL} - labels) & have)
            receipt.update(labels_added=add, labels_removed=remove)
            if add:
                api.request("POST", f"/repos/{CONTROL_REPO}/issues/{number}/labels", {"labels": add})
            for label in remove:
                api.request("DELETE", f"/repos/{CONTROL_REPO}/issues/{number}/labels/{label}")
            receipt["result"] = "labels_updated" if add or remove else "unchanged"
            if not preview:
                continue
            if "status" not in issue:
                if status is not None:
                    preview = False
                    warn("issues carry no status field: the repository is not in the issue "
                         "status preview; statuses are not set this tick")
                continue
            receipt["current_status"] = (issue["status"] or {}).get("name")
            if status is None:
                # The state keeps the status, unless it closes the issue of a
                # contribution that is not finished (it left `parked`).
                status = reopening(record, issue["status"])
                if status is None:
                    continue
                receipt["desired_status"] = status
            if matches(issue["status"], status):
                continue
            if names is not None and status not in names:
                warn(f"issue #{number}: the repository has no status {status!r}")
                receipt["result"] = "unknown_status"
                continue
            done = api.request("PATCH", f"/repos/{CONTROL_REPO}/issues/{number}", {"status": status})
            if not isinstance(done, dict) or "status" not in done:
                preview = False
                warn("the status write was ignored: the repository is not in the issue status "
                     "preview; statuses are not set this tick")
                receipt["result"] = "ignored"
            elif not matches(done["status"], status):
                raise StatusError(f"status readback is {(done['status'] or {}).get('name')!r}")
            else:
                receipt["result"] = "status_set"
        except StatusError as error:
            receipt["result"] = "failed"
            warn(f"issue #{number} ({cid}): {error}; retried next tick")
    return receipts


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    result = project(args.root, Api(os.environ.get("GH_TOKEN", "")))
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, indent=2))
