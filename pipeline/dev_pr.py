# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Open, or adopt, the same-fork development PR of a contribution, and start
CI on a development PR whose head got no workflow run.

The controller calls these itself, in its own pass (``effects``), with a
token minted for the one fork. Each reads first, writes only what is absent,
and reads back; a failed or unclear call raises ``DevPRError``, and the next
pass starts again from the read."""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request

from pipeline import collect, provisioning
from pipeline.branches import DEV_REF, UPSTREAM_REF
from pipeline.comment_links import issue_link
from pipeline.common import CONTROL_REPO


class DevPRError(ValueError):
    pass


def marker_prefix(contribution_id: str) -> str:
    """The start of the marker every development PR of a contribution
    carries, whatever revision and head it was created at."""
    return f"<!-- upstreaming-development:{contribution_id}:"


def marker(record: dict, head: str) -> str:
    """The marker of the development PR opened for ``head`` at the record's
    revision."""
    return f"{marker_prefix(record['contribution_id'])}r{record['revision']}:{head} -->"


def body(record: dict, head: str) -> str:
    paths = record["scope_paths"] or []
    return "\n".join([
        "## riscv64 development",
        "",
        "CI workspace for a bounded riscv64 contribution. This is not an upstream submission.",
        "",
        f"- Tracking issue: {issue_link(CONTROL_REPO, record['tracking_issue']['number'])}",
        f"- Verified plan: `{record['plan_evidence_id']}`",
        f"- Allowed paths: {len(paths)}",
        "",
        "<details>",
        "<summary>Allowed paths</summary>",
        "",
        ", ".join(paths) or "none",
        "",
        "</details>",
        "",
        marker(record, head),
    ])


# The states in which the controller opens the development PR of a pushed
# head: the state the head is in before CI is awaited, and
# `development.waiting_ci` for a record that waits for CI without one (which
# `open_development_pr` heals).
OPEN_STATES = ("development.fix_needed", "development.agent_running", "development.waiting_ci")


class Api(collect.Api):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # The old development PRs of the contribution (``own_branch_pulls``),
        # the only PRs it comments on.
        self.comment_prs: set[int] = set()

    def mutate(self, method: str, path: str, value: dict | None) -> dict:
        create = method == "POST" and path.endswith("/pulls")
        update = method == "PATCH" and re.search(r"/pulls/[0-9]+$", path)
        # Moving a development PR off a branch of its own (``retire``): the
        # development branch is created, the old PR is commented, and the old
        # branches are deleted.
        ref = method == "POST" and path.endswith("/git/refs") and isinstance(value, dict) \
            and set(value) == {"ref", "sha"} and value["ref"] == f"refs/heads/{DEV_REF}" \
            and isinstance(value["sha"], str) and re.fullmatch(r"[0-9a-f]{40}", value["sha"])
        number = re.search(r"/issues/([0-9]+)/comments$", path)
        comment = method == "POST" and number and int(number.group(1)) in self.comment_prs
        delete = method == "DELETE" and re.search(r"/git/refs/heads/riscv64(-[a-z0-9]+)+$", path) \
            and path.rsplit("/heads/", 1)[1] not in (DEV_REF, UPSTREAM_REF)
        if not path.startswith("/repos/") or ".." in path \
                or not (create or update or ref or comment or delete):
            raise DevPRError("unsupported development PR API operation")
        collect.write(method, path, value)
        data = None if value is None else json.dumps(value).encode()
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"Authorization": f"Bearer {self.token}",
                                              "Accept": "application/vnd.github+json",
                                              "Content-Type": "application/json",
                                              "X-GitHub-Api-Version": "2022-11-28"})
        try:
            with self._open(req, timeout=30) as response:
                raw = response.read(2 * 1024 * 1024 + 1)
        except urllib.error.HTTPError as exc:
            raise DevPRError(f"development PR API HTTP {exc.code}") from None
        if len(raw) > 2 * 1024 * 1024:
            raise DevPRError("oversized development PR response")
        return json.loads(raw) if raw else {}


# A development branch of its own, from when the contributions of a fork
# network shared a fork (`riscv64-<owner>-dev`), and the base and upstream
# branches beside it.
_OWN_BRANCH = re.compile(r"riscv64(-[a-z0-9]+)+")
SUPERSEDED_MARKER = "<!-- upstreaming-superseded:{cid} -->"


def commit_exists(api, fork: str, sha: str) -> bool:
    """Whether the commit ``sha`` is in the fork."""
    try:
        return (api.get(f"/repos/{fork}/commits/{sha}") or {}).get("sha") == sha
    except collect.CollectError as error:
        if "HTTP 404" in str(error) or "HTTP 422" in str(error):
            return False
        raise


def own_branch_pulls(api, repo: dict, record: dict) -> list[dict]:
    """The development PRs of this contribution, open or closed, whose head
    is a development branch of its own on the fork (``_OWN_BRANCH`` with
    ``-dev``), not `riscv64-dev`."""
    pulls = api.get(f"/repos/{repo['full_name']}/pulls?state=all&per_page=100")
    if not isinstance(pulls, list):
        raise DevPRError("pull request inventory is malformed")
    prefix = marker_prefix(record["contribution_id"])
    out = []
    for pr in pulls:
        head = (pr.get("head") or {}) if isinstance(pr, dict) else {}
        ref = head.get("ref")
        if isinstance(pr, dict) and prefix in (pr.get("body") or "") \
                and (head.get("repo") or {}).get("id") == repo["id"] \
                and isinstance(ref, str) and ref != DEV_REF and ref.endswith("-dev") \
                and _OWN_BRANCH.fullmatch(ref):
            out.append(pr)
    return out


def retire(api, repo: dict, record: dict, pulls: list[dict], new_number: int) -> dict:
    """Close the contribution's development PRs on a branch of its own with a
    comment that links the new PR ``new_number``, and delete their branches:
    the development branch while it is at the recorded head (now on
    `riscv64-dev`), the base branch while it is at the frozen base, and the
    upstream branch beside them while it is at either. A branch at another
    commit is kept and reported. Every step is idempotent: a closed PR, a
    posted comment and a deleted branch are found again by a retry."""
    fork = repo["full_name"]
    cid = record["contribution_id"]
    head_sha = record["fork"]["head_sha"]
    base_sha = record["upstream"]["base_sha"]
    marker = SUPERSEDED_MARKER.format(cid=cid)
    closed, deleted, kept = [], [], []
    protected = {DEV_REF, UPSTREAM_REF, repo.get("default_branch"), record["upstream"].get("base_ref")}
    for pr in pulls:
        number = int(pr["number"])
        if pr.get("state") == "open":
            comments = api.get(f"/repos/{fork}/issues/{number}/comments?per_page=100")
            if not any(marker in (c.get("body") or "") for c in comments if isinstance(c, dict)):
                api.mutate("POST", f"/repos/{fork}/issues/{number}/comments", {"body": (
                    f"Superseded by {issue_link(fork, new_number, 'pull')}: development continues on `{DEV_REF}`, "
                    f"into the fork's `{record['upstream']['base_ref']}`.\n\n{marker}")})
            api.mutate("PATCH", f"/repos/{fork}/pulls/{number}", {"state": "closed"})
            closed.append(number)
        dev = pr["head"]["ref"]
        base = (pr.get("base") or {}).get("ref")
        names = {dev: {head_sha}, dev[:-len("-dev")]: {base_sha, head_sha}}
        if isinstance(base, str) and base.endswith("-base"):
            names[base] = {base_sha}
        for name, allowed in names.items():
            if name in protected or not _OWN_BRANCH.fullmatch(name) or name in deleted:
                continue
            branch = collect.branch_head(api, fork, name)
            if branch is None:
                continue
            if branch["head"] not in allowed:
                kept.append(name)
                continue
            api.mutate("DELETE", f"/repos/{fork}/git/refs/heads/{name}", None)
            deleted.append(name)
    return {"superseded_prs": closed, "deleted_branches": sorted(deleted),
            "kept_branches": sorted(set(kept))}


def _fork(api, record: dict) -> dict:
    fork = record["fork"]
    repo = collect.repository(api, fork["name"])
    if repo["id"] != fork["repository_id"] \
            or repo.get("parent_id") != record["upstream"]["repository_id"]:
        raise DevPRError("fork identity changed")
    return repo


def _open_pulls(api, repo: dict, base_ref: str) -> list[dict]:
    owner = repo["full_name"].split("/", 1)[0]
    query = urllib.parse.urlencode({"state": "open", "head": f"{owner}:{DEV_REF}",
                                    "base": base_ref, "per_page": 100})
    pulls = api.get(f"/repos/{repo['full_name']}/pulls?{query}")
    if not isinstance(pulls, list):
        raise DevPRError("pull request inventory is malformed")
    return pulls


def _read_back(api, repo: dict, number: int, *, head: str, base_ref: str, prefix: str) -> dict:
    observed = api.get(f"/repos/{repo['full_name']}/pulls/{number}")
    if observed.get("state") != "open" or prefix not in (observed.get("body") or "") \
            or (observed.get("head") or {}).get("sha") != head \
            or (observed.get("head") or {}).get("ref") != DEV_REF \
            or ((observed.get("head") or {}).get("repo") or {}).get("id") != repo["id"] \
            or (observed.get("base") or {}).get("ref") != base_ref:
        raise DevPRError("development PR readback mismatch")
    return observed


def open_pr(record: dict, head: str, token: str, *, api=None, workflows=None) -> dict:
    """Open the development PR of ``head``, the head the controller read on
    `riscv64-dev`, or adopt the open one that carries the contribution's
    marker, and read it back. ``token`` is the fork token.

    Read first: the fork identity, the branch head (which must be ``head``),
    and the open same-fork PRs from `riscv64-dev` to the base. A PR that
    carries this contribution's marker was opened earlier (by a call whose
    answer was lost, at another head or revision): it is adopted and nothing
    is created. An unrelated or second PR is refused. Otherwise the PR is
    created. Either way the PR is read back, and the result is returned only
    when it is open, carries the marker, and shows ``head`` on `riscv64-dev`
    of the fork against the base."""
    api = api or Api(token=token)
    repo = _fork(api, record)
    found = collect.branch_head(api, repo["full_name"], DEV_REF)
    own = own_branch_pulls(api, repo, record)
    if hasattr(api, "comment_prs"):
        api.comment_prs = {int(pr["number"]) for pr in own}
    created = False
    if found is None and own and commit_exists(api, repo["full_name"], head):
        # A contribution that developed on a branch of its own: `riscv64-dev`
        # is created at the recorded head, whatever its old branch holds now
        # (``retire`` then keeps a branch at another commit and reports it).
        try:
            api.mutate("POST", f"/repos/{repo['full_name']}/git/refs",
                       {"ref": f"refs/heads/{DEV_REF}", "sha": head})
        except DevPRError as error:
            if "HTTP 403" in str(error):
                raise DevPRError("development PR API HTTP 403 creating the development branch: "
                                 "the fork token needs the App permission workflows: write "
                                 "when the series changes workflow files") from None
            raise
        found = collect.branch_head(api, repo["full_name"], DEV_REF)
        created = True
    if not found or found["head"] != head:
        raise DevPRError("development branch head changed")
    configured = (workflows or provisioning.configure_inherited_workflows)(
        provisioning.WriteApi(token=token) if workflows is None else api,
        repo["full_name"], DEV_REF)
    base_ref = record["upstream"]["base_ref"]
    pulls = _open_pulls(api, repo, base_ref)
    # Every development PR of this contribution carries its marker, whatever
    # revision and head it was created at.
    prefix = marker_prefix(record["contribution_id"])
    matching = [pr for pr in pulls if prefix in (pr.get("body") or "")]
    if len(matching) > 1 or len(matching) != len(pulls):
        raise DevPRError("existing development-head PR is ambiguous or unrelated")
    pr = matching[0] if matching else api.mutate("POST", f"/repos/{repo['full_name']}/pulls", {
        "title": "CI: develop riscv64 support",
        "head": DEV_REF,
        "base": base_ref,
        "body": body(record, head),
        "draft": False,
        "maintainer_can_modify": False,
    })
    if matching and configured["enabled"]:
        # Workflows enabled now did not see the PR open: it is closed and
        # reopened so that they run on its head.
        api.mutate("PATCH", f"/repos/{repo['full_name']}/pulls/{pr['number']}", {"state": "closed"})
        api.mutate("PATCH", f"/repos/{repo['full_name']}/pulls/{pr['number']}", {"state": "open"})
    observed = _read_back(api, repo, int(pr["number"]), head=head, base_ref=base_ref,
                          prefix=prefix)
    result = {"repository": repo["full_name"], "repository_id": repo["id"],
              "pr_id": observed["id"], "pr_number": int(observed["number"]),
              "pr_url": observed.get("html_url"), "head_sha": head, "base_ref": base_ref,
              "adopted": bool(matching),
              "enabled_workflows": configured["enabled"],
              "disabled_workflows": configured["disabled"]}
    if own:
        # The old development PR and branches of a contribution that
        # developed on a branch of its own give way to the new PR.
        result["branch_created"] = created
        result.update(retire(api, repo, record, own, int(observed["number"])))
    return result


def bootstrap_ci(record: dict, token: str, *, api=None, workflows=None,
                 enable: bool = False) -> dict:
    """Start CI on the recorded development PR, whose recorded head got no
    workflow run (GitHub does not always start a run for a push): the
    inherited workflows are configured, and the PR is closed and reopened,
    which starts the runs of its head. Read first: the fork identity, the
    branch head (which must be the recorded head), and the recorded PR,
    which must be the one open PR of the branch and carry the marker. A
    `pull_request` run that exists for the head by now is found, and nothing
    is written; a `push` run of another workflow is no CI start. With
    ``enable`` the head has a disabled workflow that may run now
    (``provisioning.startable_workflows``): the workflows are configured
    whatever runs exist, and the PR is reopened when one was enabled. The
    PR is read back open at the head."""
    api = api or Api(token=token)
    fork = record["fork"]
    head = fork["head_sha"]
    repo = _fork(api, record)
    found = collect.branch_head(api, repo["full_name"], DEV_REF)
    if not found or found["head"] != head:
        raise DevPRError("development branch head changed")
    base_ref = record["upstream"]["base_ref"]
    prefix = marker_prefix(record["contribution_id"])
    pulls = _open_pulls(api, repo, base_ref)
    if len(pulls) != 1 or pulls[0].get("number") != fork.get("pr_number") \
            or prefix not in (pulls[0].get("body") or ""):
        raise DevPRError("recorded development PR is missing, ambiguous or unrelated")
    number = int(pulls[0]["number"])
    query = urllib.parse.urlencode({"head_sha": head, "event": "pull_request", "per_page": 1})
    runs = (api.get(f"/repos/{repo['full_name']}/actions/runs?{query}") or {}).get("workflow_runs")
    written = False
    configured = {"enabled": [], "disabled": []}
    if enable or not runs:
        configured = (workflows or provisioning.configure_inherited_workflows)(
            provisioning.WriteApi(token=token) if workflows is None else api,
            repo["full_name"], DEV_REF)
    if not runs or configured["enabled"]:
        api.mutate("PATCH", f"/repos/{repo['full_name']}/pulls/{number}", {"state": "closed"})
        api.mutate("PATCH", f"/repos/{repo['full_name']}/pulls/{number}", {"state": "open"})
        written = True
    _read_back(api, repo, number, head=head, base_ref=base_ref, prefix=prefix)
    return {"repository": repo["full_name"], "pr_number": number, "head_sha": head,
            "reopened": written, "enabled_workflows": configured["enabled"],
            "disabled_workflows": configured["disabled"]}
