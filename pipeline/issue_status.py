# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Project the lifecycle of every contribution onto the status, the labels
and the links footer of the description of its tracking issue, and onto
the `Status` field of its item in the organization project "Porting Agent".

The status (GitHub issue statuses, a public preview) and the labels are a
view of the lifecycle table, never an input of it: every tick compares the
status and the labels of each tracking issue with the ones the contribution's
state maps to, and writes the difference ("lifecycle wins"). The links
footer (``issue_links``) names the development PR and the upstream PR the
record names; the description before it is never rewritten. GitHub also moves
statuses by itself (a linked pull request, an assignee), and a human may move
one: the next tick corrects it. A status write can close or reopen the issue
(`Done` and `Not planned` close it, an open status on a closed issue reopens
it); the rest of the pipeline reads a closed tracking issue like an open one.

The writes are effects of the trusted controller job, run after the state
commit with the control App's issue token. They are best effort and never
block the lifecycle: a failed write is retried by the next tick and reported
as a warning.

The project status follows the phase (``BOARD_NAMES``, and `Parked` for a
parked contribution), but for the states in ``BOARD_STATE_NAMES``: `Waiting for Human` for the waits on a human, and
`Ready to Submit` at the submission gate, `In Development` while the
submission is prepared, and `Waiting for Submission` once the
submission package is posted and a human has to open the upstream PR. It is set through the
GraphQL API with the same token (organization projects write): a tracking
issue that is not an item of the project yet is added to it, and a status the
project's own workflows or a human moved is set back by the next tick.

An item archived on the project suspends its tracking issue
(``tick.record_project_item``): the tick reads nothing else of it and writes nothing to it.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from pipeline import collect, intake, issue_links, lifecycle
from pipeline.common import ABANDONED_LABEL, CONTROL_REPO, INTAKE_LABEL, PARKED_LABEL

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

# The status of each phase, on the tracking issue and, under the name the
# project gives it, in the organization project "Porting Agent". Every phase
# of the table has one, in every activity, in a human wait and while paused.
PHASE_STATUS = {
    "queued": TODO,
    "planning": IN_PROGRESS, "development": IN_PROGRESS,
    "handoff": IN_REVIEW, "upstream_review": IN_REVIEW, "upstream_tracking": IN_REVIEW,
    "release_wait": DONE, "released": DONE,
    "parked": NOT_PLANNED, "closed": NOT_PLANNED,
}

# The organization project whose `Status` field follows the issue status.
BOARD_OWNER, BOARD_NUMBER, BOARD_FIELD = "riseproject-dev", 25, "Status"
# The project option of each issue status; the project has no `Not planned`,
# so a closed contribution keeps its project status.
BOARD_NAMES = {TODO: "Todo", IN_PROGRESS: "In Development", IN_REVIEW: "In Review",
               DONE: "Done", NOT_PLANNED: None}
# The project status of the phases the project tells apart from their issue
# status: a parked contribution is `Parked`, where a closed one keeps its
# project status.
BOARD_PARKED = "Parked"
BOARD_PHASE_NAMES = {"parked": BOARD_PARKED}
# The project status of the states that wait for a human to act, whatever
# their phase maps to. The issue status still follows the phase.
BOARD_WAITING_HUMAN, BOARD_READY_TO_SUBMIT = "Waiting for Human", "Ready to Submit"
BOARD_WAITING_FOR_SUBMISSION = "Waiting for Submission"
BOARD_STATE_NAMES = {
    **dict.fromkeys(("queued.waiting_human", "planning.waiting_human",
                     "development.waiting_human", "handoff.waiting_human",
                     "upstream_review.waiting_human",
                     "upstream_tracking.waiting_human"), BOARD_WAITING_HUMAN),
    "handoff.awaiting_submission": BOARD_READY_TO_SUBMIT,
    # The submission is still being prepared (the rewrite, the upstream
    # branch, its tests): nothing is in review upstream yet.
    "handoff.preparing": BOARD_NAMES[IN_PROGRESS],
    # The package and its prefilled pull request form are posted: a human has
    # to open the upstream PR from it.
    "handoff.waiting_upstream_pr": BOARD_WAITING_FOR_SUBMISSION,
}


class StatusError(Exception):
    def __init__(self, message: str, code: int | None = None):
        super().__init__(message)
        self.code = code


# --------------------------------------------------------------------------
# The mapping


def status_of_state(key: str) -> str:
    """The status the lifecycle state ``key`` maps to: the one of its phase.
    Every phase of the table has an answer, so a phase added to the table
    without one fails here and in the tests."""
    phase = key.split(".", 1)[0]
    if phase not in PHASE_STATUS:
        raise KeyError(f"the phase {phase!r} has no tracking issue status")
    return PHASE_STATUS[phase]


def labels_of_state(key: str) -> frozenset[str]:
    """The labels beyond the intake label that state carries."""
    phase = key.split(".", 1)[0]
    return frozenset({PARKED_LABEL} if phase == "parked"
                     else {ABANDONED_LABEL} if phase == "closed" else ())


STATE_STATUS = {key: status_of_state(key) for key in lifecycle.LIFECYCLE}


def board_status_of_state(key: str) -> str | None:
    """The project status of the lifecycle state ``key``: the one
    ``BOARD_STATE_NAMES`` gives it, else the one ``BOARD_PHASE_NAMES`` gives
    its phase, else its issue status under the project's name; ``None`` keeps
    the current one."""
    if key in BOARD_STATE_NAMES:
        return BOARD_STATE_NAMES[key]
    phase = key.split(".", 1)[0]
    if phase in BOARD_PHASE_NAMES:
        return BOARD_PHASE_NAMES[phase]
    return BOARD_NAMES[status_of_state(key)]


BOARD_STATE_STATUS = {key: board_status_of_state(key) for key in lifecycle.LIFECYCLE}


def desired(record: dict) -> tuple[str, frozenset[str]]:
    """The status and the labels a record maps to, both from its phase, also
    in a human wait and while paused."""
    key = f"{record['phase']}.{record['activity']}"
    return STATE_STATUS[key], labels_of_state(key)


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
    """``reader`` answers the reads until the first write, as in
    ``status_ledger.Api``."""

    def __init__(self, token: str, reader: collect.Api | None = None):
        if not token:
            raise StatusError("App issue token required")
        self.token = token
        self.reader = reader

    def request(self, method: str, path: str, body: dict | None = None):
        base = f"/repos/{CONTROL_REPO}/"
        if method not in ("GET", "POST", "PATCH", "DELETE") or ".." in path \
                or not (path.startswith(base + "issues") or path == base + "planning-statuses"):
            raise StatusError("invalid status API request")
        if method == "GET":
            # A read goes through the HTTP cache of the controller.
            try:
                return (self.reader or collect.Api(self.token)).get(
                    path, api_version=API_VERSION)
            except collect.CollectError as exc:
                if exc.status is None:
                    raise StatusError(f"unreachable: {exc}") from None
                raise StatusError(f"HTTP {exc.status}", exc.status) from None
        self.reader = None
        collect.write(method, path, body)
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

    def graphql(self, query: str, variables: dict) -> dict:
        if query.lstrip().startswith("mutation"):
            self.reader = None
            collect.write("GRAPHQL", "mutation", variables)
        try:
            return (self.reader or collect.Api(self.token)).graphql(query, variables)
        except collect.CollectError as exc:
            raise StatusError(str(exc), exc.status) from None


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


BOARD_QUERY = """
query($owner: String!, $number: Int!) {
  organization(login: $owner) {
    projectV2(number: $number) {
      id
      field(name: "FIELD") { ... on ProjectV2SingleSelectField { id options { id name } } }
    }
  }
}
""".replace("FIELD", BOARD_FIELD)

BOARD_ITEM_QUERY = """
query($item: ID!) {
  node(id: $item) {
    ... on ProjectV2Item {
      id
      isArchived
      fieldValueByName(name: "FIELD") { ... on ProjectV2ItemFieldSingleSelectValue { name } }
    }
  }
}
""".replace("FIELD", BOARD_FIELD)

BOARD_FIND_QUERY = """
query($owner: String!, $name: String!, $issue: Int!) {
  repository(owner: $owner, name: $name) {
    issue(number: $issue) {
      projectItems(first: 50, includeArchived: true) {
        nodes {
          id
          isArchived
          fieldValueByName(name: "FIELD") { ... on ProjectV2ItemFieldSingleSelectValue { name } }
          project { number owner { ... on Organization { login } } }
        }
      }
    }
  }
}
""".replace("FIELD", BOARD_FIELD)

# An issue that is on the project already keeps its item, which is returned.
BOARD_ADD = """
mutation($project: ID!, $content: ID!) {
  addProjectV2ItemById(input: {projectId: $project, contentId: $content}) {
    item {
      id
      isArchived
      fieldValueByName(name: "FIELD") { ... on ProjectV2ItemFieldSingleSelectValue { name } }
    }
  }
}
""".replace("FIELD", BOARD_FIELD)

BOARD_SET = """
mutation($project: ID!, $item: ID!, $field: ID!, $option: String!) {
  updateProjectV2ItemFieldValue(input: {projectId: $project, itemId: $item, fieldId: $field,
                                        value: {singleSelectOptionId: $option}}) {
    projectV2Item { id }
  }
}
"""


@dataclass(frozen=True)
class Board:
    """The ids a write to the project needs: of the project, of its status
    field, and of the option of each status name (case-folded)."""

    project_id: str
    field_id: str
    options: dict[str, str]


def read_board(api) -> Board:
    data = api.graphql(BOARD_QUERY, {"owner": BOARD_OWNER, "number": BOARD_NUMBER})
    board = (data.get("organization") or {}).get("projectV2")
    if not isinstance(board, dict):
        raise StatusError(f"the project {BOARD_OWNER}#{BOARD_NUMBER} is not readable")
    field = board.get("field")
    if not isinstance(field, dict) or not field.get("id"):
        raise StatusError(f"the project has no single select field {BOARD_FIELD!r}")
    return Board(board["id"], field["id"], {
        str(o.get("name")).casefold(): o.get("id") for o in field.get("options") or []
        if isinstance(o, dict)})


def read_board_item(api, record: dict) -> dict | None:
    """The item of the tracking issue on the project, which ``record`` names
    (`tracking_issue.project_item_id`), or ``None`` when it names none or the
    item is gone."""
    item = record["tracking_issue"].get("project_item_id")
    if item is None:
        return None
    try:
        return api.graphql(BOARD_ITEM_QUERY, {"item": item}).get("node") or None
    except StatusError as error:
        if error.code != 404:
            raise
        return None


def find_board_item(api, record: dict) -> dict | None:
    """The item of the tracking issue on the project, archived or not, found
    through the issue; ``None`` when it has none or the issue is deleted."""
    owner, name = CONTROL_REPO.split("/")
    try:
        data = api.graphql(BOARD_FIND_QUERY, {"owner": owner, "name": name,
                                              "issue": record["tracking_issue"]["number"]})
    except StatusError as error:
        if error.code != 404:
            raise
        return None
    issue = (data.get("repository") or {}).get("issue") or {}
    for item in (issue.get("projectItems") or {}).get("nodes") or []:
        project = (item or {}).get("project") or {}
        if project.get("number") == BOARD_NUMBER \
                and (project.get("owner") or {}).get("login") == BOARD_OWNER:
            return item
    return None


def board_item(api, record: dict) -> dict | None:
    """The item of the tracking issue on the project: the one the record
    names, else the one the issue has. ``None`` when it has none."""
    return read_board_item(api, record) or find_board_item(api, record)


def board_status(record: dict) -> str | None:
    """The project status ``record`` maps to; ``None`` keeps the current one."""
    return board_status_of_state(f"{record['phase']}.{record['activity']}")


def project_board(records: list[dict], receipts: list[dict], api, warn,
                  repository: Repository | None, nodes: dict[int, str]) -> None:
    """Bring the project status of every tracking issue to the one its phase
    maps to. An issue without an item on it is added to the project;
    ``nodes`` are the node ids of the issues by number. Each receipt gets
    `board_desired`, `board_current` and `board_result`."""
    try:
        board = read_board(api) if repository is None else _known(repository.board)
    except StatusError as error:
        warn(f"the project could not be read ({error}); retried next tick")
        for receipt in receipts:
            receipt["board_result"] = "unread"
        return
    for record, receipt in zip(records, receipts):
        number = record["tracking_issue"]["number"]
        status = board_status(record)
        receipt.update(board_desired=status, board_current=None)
        if status is None:
            receipt["board_result"] = "kept"
            continue
        try:
            item = board_item(api, record)
            if item is None:
                if number not in nodes:
                    # Deleted by its owner, or not read: nothing is added.
                    receipt["board_result"] = "not_added"
                    continue
                item = (api.graphql(BOARD_ADD, {"project": board.project_id,
                                                "content": nodes[number]})
                        .get("addProjectV2ItemById") or {}).get("item") or {}
                if not item.get("id"):
                    raise StatusError("the added project item has no id")
            if item.get("isArchived"):
                # GitHub refuses a write to it; the next tick records it.
                receipt["board_result"] = "archived"
                continue
            current = (item.get("fieldValueByName") or {}).get("name")
            receipt["board_current"] = current
            if str(current or "").casefold() == status.casefold():
                receipt["board_result"] = "unchanged"
                continue
            option = board.options.get(status.casefold())
            if option is None:
                warn(f"issue #{number}: the project has no status {status!r}")
                receipt["board_result"] = "unknown_status"
                continue
            api.graphql(BOARD_SET, {"project": board.project_id, "item": item["id"],
                                    "field": board.field_id, "option": option})
            receipt["board_result"] = "status_set"
        except StatusError as error:
            receipt["board_result"] = "failed"
            warn(f"issue #{number} ({record['contribution_id']}): project status: {error}; "
                 "retried next tick")


# --------------------------------------------------------------------------
# The tick


def tracking_records(root: Path) -> list[dict]:
    """One record per tracking issue: the one its commands apply to."""
    records = []
    for path in sorted((root / ".state/contributions").glob("*.json")):
        if path.is_file() and not path.is_symlink():
            records.append(json.loads(path.read_text()))
    chosen = {}
    for number in {r["tracking_issue"]["number"] for r in records}:
        chosen[number] = intake.contribution_for_issue(records, number)
    return [chosen[n] for n in sorted(chosen)]


def project_links(api, number: int, issue: dict, record: dict) -> str:
    """Bring the links footer of the description to the PRs the record names
    (``issue_links``). The issue is read again right before the write, and
    the footer is computed from that fresh description, so an edit of the
    text a human wrote since the listing is kept: only the marked footer is
    replaced. Returns ``unchanged`` or ``set``."""
    if issue_links.with_footer(issue.get("body"), record) == (issue.get("body") or ""):
        return "unchanged"
    fresh = api.request("GET", f"/repos/{CONTROL_REPO}/issues/{number}")
    if not isinstance(fresh, dict) or fresh.get("id") != issue.get("id"):
        raise StatusError("the issue is malformed")
    current = fresh.get("body") or ""
    body = issue_links.with_footer(current, record)
    if body == current:
        return "unchanged"
    done = api.request("PATCH", f"/repos/{CONTROL_REPO}/issues/{number}", {"body": body})
    if not isinstance(done, dict) or (done.get("body") or "") != body:
        raise StatusError("the description readback differs")
    issue["body"] = body
    return "set"


def _annotation(message: str) -> str:
    text = message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    return f"::warning title=Issue status::{text}"


@dataclass(frozen=True)
class Repository:
    """What every tracking issue shares: the status names of the repository
    (``None`` when it is not in the preview) and the ids of the
    project (``read_board``), or the error that kept each from being read."""

    statuses: list[str] | StatusError | None
    board: Board | StatusError


def read_repository(api) -> Repository:
    """Read once per tick what ``project`` needs beside the issue itself."""
    def read(call):
        try:
            return call(api)
        except StatusError as error:
            return error
    return Repository(read(preview_statuses), read(read_board))


def _known(value):
    if isinstance(value, StatusError):
        raise value
    return value


def project(root: Path, api, *, emit=print, records: list[dict] | None = None,
            repository: Repository | None = None,
            listed: dict[int, dict] | None = None) -> list[dict]:
    """Bring the status, the labels and the links footer of every tracking
    issue, and its project status, to the ones its contribution maps to.
    Returns one receipt per issue. ``records`` limits it to these
    contributions; ``repository`` and ``listed`` (the issues by number) are
    what the caller read already."""
    if records is None:
        records = tracking_records(root)
    receipts: list[dict] = []

    def warn(message: str) -> None:
        emit(_annotation(message))

    # The statuses the repository offers; none when it is not in the preview.
    names: list[str] | None = None
    preview = True
    try:
        names = preview_statuses(api) if repository is None else _known(repository.statuses)
        if names is None:
            preview = False
            warn("the repository is not in the issue status preview: statuses are not set this tick")
    except StatusError as error:
        preview = False
        warn(f"the issue statuses could not be listed ({error}): statuses are not set this tick")
    try:
        if listed is None:
            listed = labeled_issues(api)
    except StatusError as error:
        warn(f"the tracking issues could not be listed ({error}); retried next tick")
        receipts = [{"issue": r["tracking_issue"]["number"], "contribution": r["contribution_id"],
                     "result": "unread"} for r in records]
        project_board(records, receipts, api, warn, repository, {})
        return receipts
    direct = 0
    nodes: dict[int, str] = {}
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
            if issue is None or ("status" not in issue and preview):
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
            if issue.get("node_id"):
                nodes[number] = issue["node_id"]
            have = label_names(issue)
            add = sorted(labels - have)
            remove = sorted(({PARKED_LABEL, ABANDONED_LABEL} - labels) & have)
            receipt.update(labels_added=add, labels_removed=remove)
            if add:
                api.request("POST", f"/repos/{CONTROL_REPO}/issues/{number}/labels", {"labels": add})
            for label in remove:
                api.request("DELETE", f"/repos/{CONTROL_REPO}/issues/{number}/labels/{label}")
            receipt["result"] = "labels_updated" if add or remove else "unchanged"
            try:
                receipt["links"] = project_links(api, number, issue, record)
            except StatusError as error:
                receipt["links"] = "failed"
                warn(f"issue #{number} ({cid}): the links footer: {error}; retried next tick")
            if not preview:
                continue
            if "status" not in issue:
                preview = False
                warn("issues carry no status field: the repository is not in the issue "
                     "status preview; statuses are not set this tick")
                continue
            receipt["current_status"] = (issue["status"] or {}).get("name")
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
    project_board(records, receipts, api, warn, repository, nodes)
    return receipts
