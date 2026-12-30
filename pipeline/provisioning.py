# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Fork provisioning: the controller's pass that creates the fork and the
development branch of a request before planning (``run``, which the
reconciler calls in its own process), and the checks of inherited workflows
the other fork writers share. Never executes upstream code.

The pass mints its own App tokens (``app_token``): a creation-only token of
the fork organization, and a separate token restricted to the one fork for
the branch and the settings. The development branch of a record that names
its fork is never moved; the one a new request or a new generation finds is
moved to the bound base commit. No agent and no workflow takes part.
"""
from __future__ import annotations

import base64
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

import yaml

from pipeline import app_token, collect, isolation, lifecycle
from pipeline.branches import DEV_REF
from pipeline.common import FORK_ORG

# Why a provisioning pass failed definitely, as a closed code: the outcome
# names one of these, never free text the controller would act on.
FAILURES = ("source_changed", "fork_mismatch", "branch_conflict", "settings", "workflows",
            "write_refused", "other")

# How an existing repository at the fork's name clashes with the approved
# upstream, as a closed code the outcome, the event and the status entry share.
CLASHES = ("not_a_fork", "same_network", "other_network", "archived", "id_changed", "other")
_REPOSITORY = re.compile(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}")
_SHA = re.compile(r"[0-9a-f]{40}")
_CONTRIBUTION = re.compile(r"[A-Za-z0-9_.-]{1,200}/[0-9]{1,9}")


class ProvisionError(ValueError):
    """A definite failure of the provisioning effect, with its closed code
    and, for a fork that clashes, what was read of it (``clash``)."""

    def __init__(self, message: str = "", failure: str = "other", clash: dict | None = None):
        super().__init__(message)
        self.failure = failure
        self.clash = clash


class ProvisionRefused(ProvisionError):
    """The request is not due for provisioning: nothing was attempted, so
    this is no failure of the effect."""


class ProvisionUnconfirmed(ProvisionError):
    """A write whose answer is not a definite refusal: its effect is
    unknown, so the failure is temporary and the next pass tries again."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ProvisionError("provisioning API redirect refused")


class WriteApi(collect.Api):
    def __init__(self, token: str):
        if not token:
            raise ProvisionError("explicit scoped provisioning token required")
        super().__init__(token=token, opener=urllib.request.build_opener(NoRedirect).open,
                         follow_redirects=False)

    def _redirected(self, url: str, status: int) -> Exception:
        return ProvisionError("provisioning API redirect refused")

    def write(self, method: str, path: str, body: dict) -> dict:
        # The one update of a ref is the move of the development branch.
        if method not in ("POST", "PUT", "PATCH") or not path.startswith("/repos/") or ".." in path \
                or (method == "PATCH") != path.endswith(f"/git/refs/heads/{DEV_REF}"):
            raise ProvisionError("unsupported provisioning API operation")
        collect.write(method, path, body)
        req = urllib.request.Request(self.base + path, data=json.dumps(body).encode(), method=method,
                                     headers={"Accept": "application/vnd.github+json", "Content-Type": "application/json",
                                              "X-GitHub-Api-Version": "2022-11-28", "Authorization": f"Bearer {self.token}"})
        try:
            with self._open(req, timeout=30) as response:
                data = response.read(1024 * 1024 + 1)
                if len(data) > 1024 * 1024:
                    raise ProvisionError("oversized provisioning response")
                return json.loads(data) if data else {}
        except urllib.error.HTTPError as e:
            # 403, 404 and 422 refuse the write definitely, unless a 403 is
            # rate limiting; any other answer leaves the effect unknown.
            headers = e.headers or {}
            limited = e.code == 429 or (e.code == 403 and bool(
                headers.get("retry-after") or headers.get("x-ratelimit-remaining") == "0"))
            message = f"provisioning API {method} {path}: HTTP {e.code}"
            if e.code in (403, 404, 422) and not limited:
                raise ProvisionError(message, failure="write_refused") from None
            raise ProvisionUnconfirmed(message) from None


def refusal(record: dict, policy: dict) -> str | None:
    """Why the controller does not provision the fork of ``record`` in this
    pass, or ``None`` when it does. Nothing was attempted for a refusal, so
    it is no failure and charges nothing."""
    if policy.get("read_only", True):
        return "the policy is read-only"
    if (record.get("phase"), record.get("activity")) != ("queued", "provisioning"):
        return "the contribution is not in queued.provisioning"
    if record.get("paused"):
        return "the contribution is paused"
    up = record.get("upstream") or {}
    if not up.get("repository_id") or not up.get("base_ref") or not up.get("base_sha"):
        return "the upstream is not bound"
    return None


# The longest repository name GitHub accepts.
REPOSITORY_NAME_MAX = 100


def default_fork_name(upstream: str) -> str:
    """The name a new fork of ``upstream`` gets in the fork organization:
    ``<owner>--<repo>``, so that two upstreams of the same repository name
    never share it. A name GitHub would refuse as too long is the legacy one
    (``legacy_fork_name``)."""
    owner, repo = upstream.split("/", 1)
    name = f"{owner}--{repo}"
    return f"{FORK_ORG}/{name}" if len(name) <= REPOSITORY_NAME_MAX else legacy_fork_name(upstream)


def legacy_fork_name(upstream: str) -> str:
    """The name forks were created under before ``default_fork_name``: the
    upstream's repository name alone."""
    return f"{FORK_ORG}/{upstream.split('/', 1)[1]}"


def fork_names(record: dict) -> tuple[str, ...]:
    """The names the fork of the record may have: the one it records, else
    the default name of its upstream and then its legacy name, which a fork
    created before the default name keeps."""
    recorded = (record.get("fork") or {}).get("name")
    if recorded:
        return (recorded,)
    upstream = record["upstream"]["full_name"]
    return tuple(dict.fromkeys((default_fork_name(upstream), legacy_fork_name(upstream))))


def fork_name(record: dict) -> str:
    """The fork the record names, else the default name of the fork of its
    upstream (``default_fork_name``). A fork keeps its name when the
    upstream is renamed."""
    return fork_names(record)[0]


def repository_name(value) -> str | None:
    """The full name of a repository read from the API (or the name itself),
    only when it has the shape of one: it is shown to humans and kept."""
    if isinstance(value, dict):
        value = value.get("full_name")
    if not isinstance(value, str) or not _REPOSITORY.fullmatch(value):
        return None
    return value if isolation.clean_text(value, 201) == value else None


def clean_clash(value) -> dict | None:
    """``value`` as a bounded, redacted fork clash, or ``None`` when it is
    not one: a closed case, the existing fork's full name, its parent's and
    its network root's, and the other contribution that uses the fork."""
    if not isinstance(value, dict) or value.get("case") not in CLASHES:
        return None
    clash = {"case": value["case"]}
    for key in ("fork", "parent", "source"):
        name = repository_name(value.get(key))
        if name:
            clash[key] = name
    used = value.get("used_by")
    if isinstance(used, str) and _CONTRIBUTION.fullmatch(used) and isolation.clean_text(used, 220) == used:
        clash["used_by"] = used
    return clash if "fork" in clash else None


def clash_why(clash: dict, upstream: str | None = None) -> str:
    """One bounded line on a clash, for the event and the tick report."""
    fork = clash["fork"]
    parent, source = clash.get("parent"), clash.get("source")
    text = {
        "not_a_fork": f"{fork} exists and is not a fork",
        "same_network": f"{fork} is a fork of {parent or 'another repository'}, in the fork "
                        f"network of {upstream or 'the upstream'}",
        "other_network": f"{fork} is a fork of {parent or 'another repository'}"
                         + (f" (network root {source})" if source else "")
                         + f", an unrelated network to {upstream or 'the upstream'}",
        "archived": f"{fork} is archived",
        "id_changed": f"{fork} has another repository ID than the one recorded",
        "other": f"{fork} is not the approved fork",
    }[clash["case"]]
    if clash.get("used_by"):
        text += f"; used by {clash['used_by']}"
    return isolation.clean_text(text, 300)


def fork_user(fork: str, contribution_id: str, records) -> str | None:
    """The other contribution of ``.state`` that uses the fork ``fork``: the
    one whose record names it."""
    target = fork.lower()
    others = sorted((r for r in records if r["contribution_id"] != contribution_id),
                    key=lambda r: r["contribution_id"])
    for record in others:
        if ((record.get("fork") or {}).get("name") or "").lower() == target:
            return record["contribution_id"]
    return None


def branch_user(fork: str, contribution_id: str, records) -> str | None:
    """The other contribution that develops on the fork ``fork`` now: one
    whose record names it and is neither parked nor in a terminal state. Its
    development branch is never moved for another request."""
    target = fork.lower()
    for record in sorted(records, key=lambda r: r["contribution_id"]):
        if record["contribution_id"] != contribution_id \
                and record.get("phase") not in lifecycle.TERMINAL | {"parked"} \
                and ((record.get("fork") or {}).get("name") or "").lower() == target:
            return record["contribution_id"]
    return None


def check_fork(fork: dict, plan: dict) -> None:
    """The existing repository at the fork's name is the approved fork, or
    the run fails definitely with how it clashes."""
    parent = fork.get("parent") or {}
    case = message = None
    if not fork.get("fork"):
        case, message = "not_a_fork", "the repository at the fork's name is not a fork"
    elif parent.get("id") != plan["upstream_id"]:
        # A fork's network root is its `source`; GitHub allows one fork per
        # network in the organization.
        root = (fork.get("source") or parent).get("id")
        if root is not None and root == plan.get("network_id", plan["upstream_id"]):
            case, message = "same_network", "the fork is of another repository of the upstream's network"
        else:
            case, message = "other_network", "the fork is of an unrelated network"
    elif fork.get("archived"):
        case, message = "archived", "the fork is archived"
    elif (fork.get("full_name") or "").lower() != plan["fork"].lower():
        case, message = "other", "fork identity is not the approved fork"
    elif plan.get("fork_id") not in (None, fork["id"]):
        case, message = "id_changed", "fork repository ID changed"
    if case:
        clash = clean_clash({"case": case, "parent": parent, "source": fork.get("source"),
                             "fork": repository_name(fork) or repository_name(plan["fork"])})
        raise ProvisionError(f"fork identity/network is not the approved upstream: {message}",
                             failure="fork_mismatch", clash=clash)


def preflight(api, record: dict, policy: dict) -> dict:
    """Read the bound upstream and the repository at the fork's name, and
    return what the pass does: create the fork, or reuse the one found. A
    record that names its fork (a request that returned by a refresh) keeps
    it: the fork must be that repository, and it is never created again."""
    why = refusal(record, policy)
    if why:
        raise ProvisionRefused(why)
    up, recorded = record["upstream"], record.get("fork") or {}
    source = api.get(f"/repos/{up['full_name']}")
    if source["id"] != up["repository_id"] or source["full_name"].lower() != up["full_name"].lower():
        raise ProvisionError("upstream repository identity changed", failure="source_changed")
    commit = api.get(f"/repos/{up['full_name']}/git/commits/{up['base_sha']}")
    if commit["sha"] != up["base_sha"]:
        raise ProvisionError("upstream base commit identity changed", failure="source_changed")
    names = fork_names(record)

    def planned(name: str) -> dict:
        return {"contribution_id": record["contribution_id"], "revision": record["revision"],
                "upstream": up["full_name"], "upstream_id": up["repository_id"],
                "network_id": (source.get("source") or {}).get("id") or up["repository_id"],
                "fork": name, "fork_name": name.split("/", 1)[1],
                "fork_id": recorded.get("repository_id"), "recorded": bool(recorded),
                "base_sha": up["base_sha"], "create": False}
    try:
        fork = api.get(f"/repos/{names[0]}")
    except collect.CollectError as e:
        if "HTTP 404" not in str(e):
            raise
        if recorded:
            raise ProvisionError("the recorded fork disappeared; it is not created again",
                                 failure="fork_mismatch") from None
        legacy = _legacy_fork(api, names[1:], planned)
        if legacy is not None:
            return legacy
        return dict(planned(names[0]), create=True)
    plan = planned(names[0])
    check_fork(fork, plan)
    plan["fork_id"] = fork["id"]
    return plan


def _legacy_fork(api, names: tuple[str, ...], planned) -> dict | None:
    """The plan that reuses the fork of the upstream found at its legacy
    name (``legacy_fork_name``), or ``None`` when no repository there is
    that fork: GitHub keeps one fork of a network in the organization, so a
    fork created under the legacy name is reused rather than created again.
    A repository at the legacy name that is not the fork of this upstream
    belongs to another upstream, and the fork is created at the default
    name."""
    for name in names:
        try:
            fork = api.get(f"/repos/{name}")
        except collect.CollectError as e:
            if "HTTP 404" not in str(e):
                raise
            continue
        plan = planned(name)
        try:
            check_fork(fork, plan)
        except ProvisionError:
            continue
        plan["fork_id"] = fork["id"]
        return plan
    return None


# The bounded wait after `POST /repos/{upstream}/forks`: GitHub creates a
# fork in the background, answers for the repository before its git data is
# copied, and the controller waits in its own run, for at most 15 minutes.
FORK_WAIT_SECONDS = 900
FORK_POLL_SECONDS = 10
FORK_POLL_ATTEMPTS = FORK_WAIT_SECONDS // FORK_POLL_SECONDS + 1


def _existing_fork(reader, plan: dict) -> dict | None:
    try:
        return reader.get(f"/repos/{plan['fork']}")
    except collect.CollectError as e:
        if "HTTP 404" not in str(e):
            raise
        return None


def populated(reader, plan: dict, fork: dict) -> bool:
    """Whether the git data of the fork is readable: its default branch
    resolves and the bound base commit is read in it. A fork GitHub is still
    filling answers 404, or 409 for an empty repository."""
    try:
        if collect.branch_head(reader, plan["fork"], fork["default_branch"]) is None:
            return False
        reader.get(f"/repos/{plan['fork']}/git/commits/{plan['base_sha']}")
    except collect.CollectError as e:
        if "HTTP 404" in str(e) or "HTTP 409" in str(e):
            return False
        raise
    return True


def start(reader, creator, plan: dict) -> tuple[dict, bool]:
    """Reuse the matching fork, or create it (`POST /repos/{upstream}/forks`)
    without waiting for it. Returns the plan and whether the fork was just
    created, so its git data is still to be waited for (``wait_for_forks``).
    A fork found here is not waited for: when its git data is not readable,
    the next pass reads it again."""
    existing = _existing_fork(reader, plan)
    if existing is not None:
        check_fork(existing, plan)
        if not populated(reader, plan, existing):
            raise ProvisionUnconfirmed("the git data of the fork is not readable yet")
        return dict(plan, fork_id=existing["id"], created=False), False
    if not plan["create"] or creator is None:
        raise ProvisionError("fork disappeared; not authorized to recreate it",
                             failure="fork_mismatch")
    # Copy the tags too: a version read from git tags needs them.
    result = creator.write("POST", f"/repos/{plan['upstream']}/forks",
                           {"organization": FORK_ORG, "name": plan["fork_name"], "default_branch_only": False})
    check_fork(result, plan)
    return dict(plan, fork_id=result["id"], created=True), True


def wait_for_forks(reader, plans: list[dict], *, sleep=time.sleep
                   ) -> dict[str, BaseException | None]:
    """Wait, within one bound for all of them (``FORK_WAIT_SECONDS``), until
    every fork of ``plans`` that was just created answers with its git data
    (``populated``). Returns, by fork, ``None`` once it answers, or the error
    that ends its wait: a fork that is not readable within the bound is not
    a definite failure, and the next pass finds and reuses it."""
    done: dict[str, BaseException | None] = {}
    for attempt in range(FORK_POLL_ATTEMPTS):
        waiting = [plan for plan in plans if plan["fork"] not in done]
        if not waiting:
            break
        if attempt:
            sleep(FORK_POLL_SECONDS)
        for plan in waiting:
            name = plan["fork"]
            try:
                found = _existing_fork(reader, plan)
                if found is not None:
                    check_fork(found, plan)
                    if populated(reader, plan, found):
                        done[name] = None
            except Exception as error:  # the error is the outcome of that fork
                done[name] = error
    for plan in plans:
        done.setdefault(plan["fork"], ProvisionUnconfirmed(
            "the fork did not answer with its git data within the bound after its creation"))
    return done


def create_or_reuse(reader, creator, plan: dict, *, sleep=time.sleep) -> dict:
    """Create the fork and wait within the bound until it answers with its
    git data, or reuse the matching one (``start``, ``wait_for_forks``)."""
    plan, created = start(reader, creator, plan)
    if created:
        error = wait_for_forks(reader, [plan], sleep=sleep)[plan["fork"]]
        if error is not None:
            raise error
    return plan


def _literal_false(value) -> bool:
    return value is False or isinstance(value, str) and value.strip().lower() in ("false", "${{ false }}")


# The events a workflow may be triggered by that the pipeline never causes
# on its own: it opens, closes, reopens and edits development PRs, pushes
# and creates its own branches, deletes old ones and comments on PRs and
# commits, and never publishes a release or pushes a tag. Its one manual
# dispatch is the handoff's dispatch of the project's CI on the clean head
# (``handoff.dispatch_clean_head_ci``), which dispatches no workflow whose
# writing job a dispatch can reach (``dispatch_problem``, with only
# ``DISPATCH_GATE_EVENTS`` as gates), so `workflow_dispatch` is a gate of
# the workflows the pipeline enables but not of the ones it dispatches.
GATE_EVENTS = ("workflow_dispatch", "release")
DISPATCH_GATE_EVENTS = ("release",)
# The events that run a workflow with the base repository's authority on
# behalf of a pull request or another run: never enabled.
PRIVILEGED_EVENTS = ("pull_request_target", "workflow_run")
# The branches the pipeline pushes, and the old per-contribution branches it
# deletes, all start with this.
PIPELINE_BRANCH_PREFIX = "riscv64"


def triggers(workflow: dict) -> dict:
    """The events of a workflow (its `on`, which YAML 1.1 reads as ``True``)
    with their filters, ``{}`` when it has none."""
    on = workflow.get("on", workflow.get(True))
    if isinstance(on, str):
        return {on: None}
    if isinstance(on, list):
        return {str(event): None for event in on}
    return dict(on) if isinstance(on, dict) else {}


def _pattern_may_match(pattern) -> bool:
    """Whether a branch filter pattern may match a branch the pipeline
    pushes: every such branch starts with `riscv64`. A negated or malformed
    pattern may."""
    if not isinstance(pattern, str) or pattern.startswith("!"):
        return True
    literal = re.split(r"[*?\[+]", pattern, maxsplit=1)[0]
    has_glob = literal != pattern
    if not has_glob:
        return pattern.startswith(PIPELINE_BRANCH_PREFIX)
    return PIPELINE_BRANCH_PREFIX.startswith(literal) or literal.startswith(PIPELINE_BRANCH_PREFIX)


def _push_may_fire(spec) -> bool:
    """Whether a `push` trigger fires on a push of a branch the pipeline
    writes: not when it filters tags only, or branches none of which may be
    a pipeline branch."""
    if not isinstance(spec, dict):
        return True
    if "branches-ignore" in spec:
        return True
    if "branches" in spec:
        branches_ = spec["branches"]
        branches_ = branches_ if isinstance(branches_, list) else [branches_]
        return any(_pattern_may_match(b) for b in branches_)
    # Tags alone, or tags-ignore alone, never match a branch push.
    return not ("tags" in spec or "tags-ignore" in spec)


def pipeline_events(workflow: dict, gates=GATE_EVENTS) -> frozenset[str]:
    """The triggers of the workflow that an event the pipeline causes may
    fire: every one but those of ``gates`` and a `push` that cannot match a
    pipeline branch."""
    return frozenset(event for event, spec in triggers(workflow).items()
                     if event not in gates and not (event == "push" and not _push_may_fire(spec)))


def may_fire_on_pipeline_events(workflow: dict, gates=GATE_EVENTS) -> bool:
    """Whether an event the pipeline causes may trigger the workflow
    (``pipeline_events``). An unknown shape may."""
    return not triggers(workflow) or bool(pipeline_events(workflow, gates))


_TAG_REF = re.compile(r"""startswith\(\s*github\.(?:event\.)?ref\s*,\s*'refs/tags(?:/[^']*)?'\s*\)""")
_EVENT_IS = re.compile(r"""github\.event_name\s*==\s*'([a-z_]+)'|'([a-z_]+)'\s*==\s*github\.event_name""")
_EVENT_IS_NOT = re.compile(r"""github\.event_name\s*!=\s*'([a-z_]+)'|'([a-z_]+)'\s*!=\s*github\.event_name""")
_INPUT = re.compile(r"""(?:github\.event\.)?inputs\.([a-z0-9_-]+)""")
_REF_TYPE_TAG = re.compile(r"""github\.ref_type\s*==\s*'tag'|'tag'\s*==\s*github\.ref_type""")
# An equality test that the ref is one named branch, read lowercased:
# `github.ref_name == '<b>'`, or `github.ref` (`github.event.ref`) against
# `refs/heads/<b>`, in either order.
_BRANCH_IS = re.compile(r"""github\.ref_name\s*==\s*'([^']*)'|'([^']*)'\s*==\s*github\.ref_name"""
                        r"""|github\.(?:event\.)?ref\s*==\s*'refs/heads/([^']*)'"""
                        r"""|'refs/heads/([^']*)'\s*==\s*github\.(?:event\.)?ref""")
# An equality test of the repository's owner, or of the repository itself.
_OWNER_IS = re.compile(r"""github\.repository_owner\s*==\s*'([^']*)'|'([^']*)'\s*==\s*github\.repository_owner"""
                       r"""|github\.repository\s*==\s*'([^'/]*)/[^'/]+'|'([^'/]*)/[^'/]+'\s*==\s*github\.repository""")


# The events whose ref, when the pipeline causes them, is never a branch of
# the project: a `pull_request` (`refs/pull/<n>/merge`), a push of its own
# `riscv64` branches, and, among ``pipeline_events`` only when it is no gate
# (``dispatch_problem``), the handoff's dispatch on `riscv64`. Any other
# event (`schedule`, `issue_comment`, ...) runs on the default branch.
BRANCH_GATE_EVENTS = frozenset({"pull_request", "push", "workflow_dispatch"})


def _not_a_pipeline_branch(name: str) -> bool:
    """Whether ``name``, a literal branch name read lowercased, is none the
    events the pipeline causes ever have as `github.ref_name`: not a branch
    it pushes (all start with `riscv64`, ``_pattern_may_match``), not the
    `<n>/merge` of a `pull_request`, and with no glob character, which an
    equality test does not expand but which is refused all the same."""
    return bool(name) and not re.search(r"[*?\[\]+!\s]", name) \
        and not _pattern_may_match(name) and not re.fullmatch(r"[0-9]+/merge", name)


def _split_top(expr: str, op: str) -> list[str]:
    """``expr`` split on ``op`` outside parentheses and quotes."""
    parts, depth, quoted, start, i = [], 0, False, 0, 0
    while i < len(expr):
        ch = expr[i]
        if ch == "'":
            quoted = not quoted
        elif not quoted and ch == "(":
            depth += 1
        elif not quoted and ch == ")":
            depth -= 1
        elif not quoted and depth == 0 and expr.startswith(op, i):
            parts.append(expr[start:i])
            i += len(op)
            start = i
            continue
        i += 1
    parts.append(expr[start:])
    return parts


def _wrapped(expr: str) -> bool:
    """Whether the whole of ``expr`` is one parenthesized group."""
    if not (expr.startswith("(") and expr.endswith(")")):
        return False
    depth, quoted = 0, False
    for i, ch in enumerate(expr):
        if ch == "'":
            quoted = not quoted
        elif not quoted and ch == "(":
            depth += 1
        elif not quoted and ch == ")":
            depth -= 1
            if depth == 0 and i != len(expr) - 1:
                return False
    return depth == 0


def _strip_parens(expr: str) -> str:
    expr = expr.strip()
    while _wrapped(expr):
        expr = expr[1:-1].strip()
    return expr


def false_inputs(workflow: dict) -> frozenset[str]:
    """The `workflow_dispatch` inputs that are false whenever the pipeline
    triggers the workflow: boolean inputs that are not required and default
    to false. The pipeline never passes an input (the handoff dispatches with
    none), and an input is empty on every other event, so a bare test of
    such an input is false on every event the pipeline causes."""
    spec = triggers(workflow).get("workflow_dispatch")
    inputs = spec.get("inputs") if isinstance(spec, dict) else None
    if not isinstance(inputs, dict):
        return frozenset()
    return frozenset(str(name).lower() for name, i in inputs.items()
                     if isinstance(i, dict) and i.get("type") == "boolean"
                     and not i.get("required") and i.get("default") in (None, False, "false"))


def _gated(expr: str, gates=GATE_EVENTS, inputs=frozenset(), fires=frozenset()) -> bool:
    """Whether a job condition is false on every event the pipeline causes:
    a disjunction of terms each of which is, a conjunction of which one
    factor is: a test that `github.ref` (or `github.event.ref`) is a tag, or
    that `github.ref_type` is `tag`, or that `github.event_name` is one of
    ``gates``, a bare test of one of ``inputs`` (``false_inputs``), or
    `false`; or a test that `github.event_name` is not the one event of
    ``fires`` (``pipeline_events``), the only trigger of the workflow the
    pipeline can fire; or an equality test that the ref is one named branch
    the pipeline cannot push (`github.ref_name == 'main'`, `github.ref` or
    `github.event.ref` `== 'refs/heads/main'`, ``_not_a_pipeline_branch``);
    or an equality test that the repository's owner is not the fork
    organization (`github.repository_owner == 'o'`, `github.repository ==
    'o/r'`). Anything else is not a gate.

    The branch test is false on every event the pipeline causes: on a
    `pull_request` event `github.ref` is `refs/pull/<n>/merge`,
    `github.ref_name` is `<n>/merge` and `github.event.ref` is empty, so
    neither equals a branch; on a push or a dispatch of `riscv64-dev` or
    `riscv64` they name that branch, which ``_pattern_may_match`` refuses.
    Any other trigger the pipeline may cause (`schedule`, `issue_comment`)
    runs on the fork's default branch, where the test may hold, so the
    branch test gates only when ``fires`` is not empty and within
    ``BRANCH_GATE_EVENTS``.
    GitHub compares strings ignoring case, and the atom is read lowercased,
    so `'RISCV64'` is refused too. A `!=` test, a prefix test
    (`startsWith(github.ref, 'refs/heads/main')`) and a test of
    `github.head_ref` or `github.base_ref` (the PR's branches) are no gate.
    The owner test is false because every workflow the pipeline causes runs
    in a fork of ``FORK_ORG``, which GitHub compares ignoring case too."""
    expr = _strip_parens(expr)
    terms = _split_top(expr, "||")
    if len(terms) > 1:
        return all(_gated(term, gates, inputs, fires) for term in terms)
    factors = _split_top(expr, "&&")
    if len(factors) > 1:
        return any(_gated(factor, gates, inputs, fires) for factor in factors)
    atom = _strip_parens(expr).lower()
    if atom == "false":
        return True
    if atom.startswith("!"):
        return False
    if _TAG_REF.fullmatch(atom) or _REF_TYPE_TAG.fullmatch(atom):
        return True
    branch = _BRANCH_IS.fullmatch(atom)
    if branch:
        return bool(fires) and fires <= BRANCH_GATE_EVENTS \
            and _not_a_pipeline_branch(next(g for g in branch.groups() if g is not None))
    owner = _OWNER_IS.fullmatch(atom)
    if owner:
        name = next(g for g in owner.groups() if g is not None)
        return bool(name) and name != FORK_ORG.lower()
    named = _INPUT.fullmatch(atom)
    if named:
        return named.group(1) in inputs
    other = _EVENT_IS_NOT.fullmatch(atom)
    if other:
        return fires == {other.group(1) or other.group(2)}
    event = _EVENT_IS.fullmatch(atom)
    return bool(event) and (event.group(1) or event.group(2)) in gates


def job_gated(condition, gates=GATE_EVENTS, inputs=frozenset(), fires=frozenset()) -> bool:
    """Whether a job's `if:` keeps it from running on the events the
    pipeline causes (``_gated``), whether or not it is written in `${{ }}`."""
    if condition is False:
        return True
    if not isinstance(condition, str):
        return False
    text = condition.strip()
    if text.startswith("${{") and text.endswith("}}") and text.count("${{") == 1:
        text = text[3:-2]
    elif "${{" in text:
        return False
    return _gated(text, gates, inputs, fires)


# Scopes whose `write` writes nothing the fork organization holds: an OIDC
# token of a `riseproject-upstreaming` fork is trusted by no relying party
# (the organization has no secrets and no configured external OIDC trust),
# so a publisher it reaches fails out of the box, as the worker prompt states.
UNTRUSTED_SCOPES = frozenset({"id-token"})


def _writes(permissions) -> list[str]:
    """The scopes a `permissions` value grants write to, ``UNTRUSTED_SCOPES``
    left out; ``["all"]`` for `write-all` or a shape that is not read."""
    if permissions is None:
        return []
    if isinstance(permissions, str):
        return [] if permissions in ("read-all", "{}") else ["all"]
    if not isinstance(permissions, dict):
        return ["all"]
    return sorted(str(k) for k, v in permissions.items()
                  if v not in ("read", "none") and str(k) not in UNTRUSTED_SCOPES)


def workflow_problem(workflow: dict, text: str, gates=GATE_EVENTS) -> str | None:
    """Why the pipeline must not let a workflow run on the fork, or ``None``.

    The pipeline causes `pull_request` events and pushes of its own branches
    on the fork, so a workflow it enables runs on them. A workflow triggered
    by `pull_request_target` or `workflow_run` is never enabled. Every job
    that writes (any scope at `write` but those of ``UNTRUSTED_SCOPES``, from
    its own `permissions` or else the workflow's) must be unable to run on those
    events: its `if:` gates it to tags, a release or a manual dispatch
    (``job_gated``), or the whole workflow cannot be triggered by them
    (``may_fire_on_pipeline_events``). A bare test of a boolean
    `workflow_dispatch` input that defaults to false is a gate too
    (``false_inputs``), and so is `github.event_name != 'pull_request'` when
    `pull_request` is the only trigger those events can fire
    (``pipeline_events``), and so is an equality test that the ref is one
    named branch the pipeline cannot push, when those events are only
    `pull_request` and `push`, or that the repository's owner is
    not the fork organization. A job's `environment:` is no gate: GitHub creates an
    environment that the fork does not configure, with no protection rule,
    when a job first names it. ``gates`` are the events counted as gates."""
    events = triggers(workflow)
    privileged = [e for e in PRIVILEGED_EVENTS if e in events
                  or re.search(rf"\b{e}\s*:", text)]
    if privileged:
        return f"triggered by {', '.join(privileged)}"
    fires = may_fire_on_pipeline_events(workflow, gates)
    events_fired = pipeline_events(workflow, gates)
    inputs = false_inputs(workflow)
    default = workflow.get("permissions")
    jobs = workflow.get("jobs")
    if not isinstance(jobs, dict):
        return None
    for name, job in jobs.items():
        if not isinstance(job, dict) or _literal_false(job.get("if")):
            continue
        writes = _writes(job["permissions"] if "permissions" in job else default)
        if writes and fires and not job_gated(job.get("if"), gates, inputs, events_fired):
            gated_to = ("tags, a release or a manual dispatch" if "workflow_dispatch" in gates
                        else "tags or a release")
            return (f"job {str(name)[:60]} writes {', '.join(writes)[:80]} and is not gated to "
                    f"{gated_to}")
    return None


def dispatch_problem(workflow: dict, text: str) -> str | None:
    """Why the pipeline must not dispatch a workflow with no inputs, or
    ``None``: ``workflow_problem`` with only ``DISPATCH_GATE_EVENTS`` as
    gates, so a writing job that a manual dispatch reaches keeps it from
    being dispatched; a boolean input that defaults to false still gates,
    since the dispatch passes none."""
    return workflow_problem(workflow, text, DISPATCH_GATE_EVENTS)



# The `pull_request` types that a development PR's opening, a push to it
# and its reopening cause (GitHub's default when a workflow names none).
PR_TYPES = ("opened", "synchronize", "reopened")


def _branch_matches(pattern, name: str) -> bool:
    """Whether a branch filter pattern matches ``name`` (`*` and `**` as any
    text, `?` one character); a pattern that is not text never does."""
    if not isinstance(pattern, str):
        return False
    regex = re.escape(pattern).replace(r"\*\*", ".*").replace(r"\*", "[^/]*").replace(r"\?", ".")
    return re.fullmatch(regex, name) is not None


def pull_request_mismatch(workflow: dict, base_ref: str) -> str | None:
    """Why a development PR into ``base_ref`` does not trigger the workflow
    by `pull_request`, or ``None`` when it may: no `pull_request` trigger, a
    `branches` filter that does not name the base, a `branches-ignore` that
    does, or `types` without the opening, push or reopening of a PR."""
    events = triggers(workflow)
    if "pull_request" not in events:
        return "no pull_request trigger"
    spec = events["pull_request"]
    if not isinstance(spec, dict):
        return None
    listed = spec.get("branches")
    if listed is not None:
        listed = listed if isinstance(listed, list) else [listed]
        if not any(_branch_matches(b, base_ref) for b in listed):
            return f"pull_request branches {', '.join(map(str, listed))[:80]} skip {base_ref}"
    ignored = spec.get("branches-ignore")
    if ignored is not None:
        ignored = ignored if isinstance(ignored, list) else [ignored]
        if any(_branch_matches(b, base_ref) for b in ignored):
            return f"pull_request branches-ignore names {base_ref}"
    types = spec.get("types")
    if types is not None:
        types = types if isinstance(types, list) else [types]
        if not set(PR_TYPES) & set(map(str, types)):
            return f"pull_request types {', '.join(map(str, types))[:60]} skip a new PR"
    return None


def actions_workflows(api, fork: str) -> list[dict]:
    """The Actions inventory of the fork: every workflow GitHub has
    registered, from every page, however many there are."""
    return api.paginate_all(f"/repos/{fork}/actions/workflows?per_page=100", key="workflows")


def startable_workflows(api, fork: str, base_sha: str, head: str, base_ref: str) -> list[str]:
    """The workflows the series changes that are not active on the fork
    although they may run at ``head``: listed in the Actions inventory in
    another state than `active`, different at ``head`` from the base commit,
    safe (``workflow_problem``), and triggered by a development PR into
    ``base_ref`` (``pull_request_mismatch``). The safety check disabled such
    a workflow at an earlier head, and nothing else enables it once a later
    commit made it safe. A workflow the series does not change is left as it
    is. Reads only; the inventory comes first, and a fork whose workflows
    are all active needs no other read."""
    inactive = {w.get("path") for w in actions_workflows(api, fork)
                if isinstance(w, dict) and w.get("state") != "active"}
    if not inactive:
        return []

    def blobs(ref: str) -> dict:
        try:
            listed = api.get(f"/repos/{fork}/contents/.github/workflows?ref={ref}")
        except collect.CollectError as error:
            if "HTTP 404" in str(error):
                return {}
            raise
        return {e.get("path"): e.get("sha") for e in listed or []
                if isinstance(e, dict) and e.get("type") == "file"}

    at_head = blobs(head)
    candidates = sorted(path for path in inactive & set(at_head)
                        if path.endswith((".yml", ".yaml")))
    if not candidates:
        return []
    at_base = blobs(base_sha)
    out = []
    for path in candidates:
        if at_head[path] == at_base.get(path):
            continue
        data = api.get(f"/repos/{fork}/contents/{urllib.parse.quote(path, safe='/')}?ref={head}")
        try:
            text = base64.b64decode(data["content"]).decode()
            workflow = yaml.safe_load(text)
        except (KeyError, TypeError, ValueError, yaml.YAMLError):
            continue
        if isinstance(workflow, dict) and not _workflow_unsafe(workflow, text) \
                and pull_request_mismatch(workflow, base_ref) is None:
            out.append(path)
    return out


def _workflow_unsafe(workflow: dict, text: str) -> bool:
    return workflow_problem(workflow, text) is not None


def _not_a_workflow(entry: dict) -> bool:
    """Whether a listed entry of ``.github/workflows`` is one GitHub never
    runs: a directory, or a regular file whose name is not ``.yml`` or
    ``.yaml``. Any other entry is scanned, and an unexpected one fails."""
    name = entry.get("name")
    if entry.get("type") == "dir":
        return True
    return entry.get("type") == "file" and isinstance(name, str) \
        and not name.endswith((".yml", ".yaml"))


def configure_inherited_workflows(api, fork: str, content_ref: str) -> dict[str, list[str]]:
    """Enable safe CI and disable privileged/publication workflows.
    Contents are the authoritative inventory because a fresh public fork can
    report zero Actions workflows until one is explicitly enabled.

    GitHub registers the workflows of a fork asynchronously after Actions is
    enabled, may never register every workflow of a fork with many of them,
    and a workflow it has not registered can be neither enabled nor disabled
    by the API (404). Such a workflow is listed under ``unregistered`` and
    never fails the pass: one that passes the safety scan needs no write,
    since GitHub registers it active on its first trigger, and one that must
    be disabled is listed under ``to_disable`` too, for the controller to
    disable once it is registered (``registered_to_disable``). Only an empty
    inventory reapplies the Actions switch. A branch with no
    `.github/workflows` directory has no inherited workflow to configure."""
    try:
        entries = api.get(f"/repos/{fork}/contents/.github/workflows?ref={urllib.parse.quote(content_ref)}")
    except collect.CollectError as e:
        # A project without `.github/workflows` answers 404 for the listing.
        # It has no inherited workflow when the branch itself is readable;
        # a branch that is not readable leaves the 404 a failed read.
        if "HTTP 404" not in str(e) or collect.branch_head(api, fork, content_ref) is None:
            raise
        entries = []
    if not isinstance(entries, list):
        raise ProvisionError("workflow contents inventory is missing", failure="workflows")
    # GitHub runs only the .yml and .yaml files directly under
    # .github/workflows: a subdirectory (shared scripts, reusable action
    # code) or another file there is never a workflow, so it is not scanned.
    entries = [entry for entry in entries if not _not_a_workflow(entry)]
    inventory = actions_workflows(api, fork)
    registered_now = False
    if entries and not inventory:
        # GitHub can leave every inherited workflow unregistered on a fresh public
        # fork even when repository Actions is enabled. Reapply the repository
        # Actions switch with the one-fork Administration token, then read
        # the inventory again before opening/reopening a PR.
        api.write("PUT", f"/repos/{fork}/actions/permissions", {"enabled": False})
        api.write("PUT", f"/repos/{fork}/actions/permissions", {"enabled": True, "allowed_actions": "all"})
        inventory = actions_workflows(api, fork)
        if not inventory:
            raise ProvisionError("fork workflows remain unregistered after Actions re-enable",
                                 failure="settings")
        registered_now = True
    states = {wf.get("path"): wf.get("state") for wf in inventory}
    names = [entry.get("name") for entry in entries if entry.get("type") == "file"]
    if len(names) != len(set(names)):
        raise ProvisionError("workflow filenames must be unique", failure="workflows")
    changed = {"enabled": [], "disabled": [], "unregistered": [], "to_disable": []}
    scanned = []
    for entry in entries:
        path = entry.get("path")
        if entry.get("type") != "file" or not isinstance(path, str) \
                or not path.startswith(".github/workflows/") or ".." in path.split("/") \
                or not path.endswith((".yml", ".yaml")):
            raise ProvisionError("unexpected inherited workflow path", failure="workflows")
        data = api.get(f"/repos/{fork}/contents/{urllib.parse.quote(path, safe='/')}?ref={urllib.parse.quote(content_ref)}")
        if data.get("type") != "file" or data.get("encoding") != "base64":
            raise ProvisionError("workflow must be a regular data file", failure="workflows")
        raw = base64.b64decode(data["content"])
        if len(raw) > 1024 * 1024:
            raise ProvisionError("oversized inherited workflow", failure="workflows")
        text = raw.decode()
        workflow = yaml.safe_load(text)
        if not isinstance(workflow, dict):
            raise ProvisionError("invalid inherited workflow", failure="workflows")
        scanned.append((entry, path, _workflow_unsafe(workflow, text)))
    for entry, path, unsafe in scanned:
        state = states.get(path)
        identifier = urllib.parse.quote(entry["name"], safe="")
        if state is None:
            # Not in the inventory: nothing to enable or disable yet, GitHub
            # registers it active when an event first triggers it.
            changed["unregistered"].append(path)
            if unsafe:
                changed["to_disable"].append(path)
        elif unsafe:
            if state == "active":
                api.write("PUT", f"/repos/{fork}/actions/workflows/{identifier}/disable", {})
            changed["disabled"].append(path)
        elif state != "active":
            api.write("PUT", f"/repos/{fork}/actions/workflows/{identifier}/enable", {})
            changed["enabled"].append(path)
        elif registered_now:
            # Registration itself changed CI eligibility even when GitHub
            # immediately reports the safe workflow as active. The caller must
            # emit one normal PR event for the already-open development PR.
            changed["enabled"].append(path)
    return changed


def registered_to_disable(api, fork: str, paths: list[str]) -> tuple[list[str], list[str]]:
    """Of ``paths``, the workflows a pass found unsafe before GitHub had
    registered them, those to disable now (registered, active, and still
    unsafe on the development branch or absent from it) and those already
    inactive. The others stay to be disabled. Reads only."""
    states = {wf.get("path"): wf.get("state") for wf in actions_workflows(api, fork)}
    active = [path for path in paths if states.get(path) == "active"]
    unsafe = []
    for path in active:
        try:
            data = api.get(f"/repos/{fork}/contents/{urllib.parse.quote(path, safe='/')}"
                           f"?ref={urllib.parse.quote(DEV_REF)}")
        except collect.CollectError as e:
            if "HTTP 404" not in str(e):
                raise
            unsafe.append(path)
            continue
        try:
            text = base64.b64decode(data["content"]).decode()
            workflow = yaml.safe_load(text)
        except (KeyError, TypeError, ValueError, yaml.YAMLError):
            unsafe.append(path)
            continue
        if not isinstance(workflow, dict) or _workflow_unsafe(workflow, text):
            unsafe.append(path)
    return unsafe, [path for path in paths if path in states and path not in active]


def disable_workflows(api, fork: str, paths: list[str]) -> list[str]:
    """Disable the registered workflows ``paths`` and return those that read
    back inactive."""
    for path in paths:
        identifier = urllib.parse.quote(path.rsplit("/", 1)[1], safe="")
        api.write("PUT", f"/repos/{fork}/actions/workflows/{identifier}/disable", {})
    active = {wf.get("path") for wf in actions_workflows(api, fork) if wf.get("state") == "active"}
    return [path for path in paths if path not in active]


def initialize(api, plan: dict) -> dict:
    """Set the fork's Actions to read-only, disable the inherited workflows
    that must not run, put the development branch at the base commit, and
    read it back. For a record that names its fork the branch must exist and
    keeps its head. For any other request the branch is created at the base
    commit, or, when an earlier generation or request left it at another
    head, moved there (``replaced_head`` names the head it had). While
    another contribution develops on the fork (``used_by``), the request is
    refused before any write, wherever the branch is."""
    fork = api.get(f"/repos/{plan['fork']}")
    check_fork(fork, plan)
    head = collect.branch_head(api, plan["fork"], DEV_REF)
    replaced = None
    if plan.get("recorded"):
        if not head:
            raise ProvisionError("recorded branch disappeared; recreation is not authorized",
                                 failure="branch_conflict")
    elif plan.get("used_by"):
        # Wherever the branch is: the other contribution may not have pushed
        # yet, and its branch is then still at the base commit.
        raise ProvisionError(f"{DEV_REF} is the development branch of {plan['used_by']}; "
                             "it is not shared", failure="branch_conflict")
    elif head and head["head"] != plan["base_sha"]:
        replaced = head["head"]
    # Avoid requiring repository-administration permission when the organization
    # and newly created fork already have the fail-closed desired settings. If a
    # setting differs, attempt the narrow write and require exact readback.
    permissions = api.get(f"/repos/{plan['fork']}/actions/permissions/workflow")
    if permissions.get("default_workflow_permissions") != "read" \
            or permissions.get("can_approve_pull_request_reviews"):
        api.write("PUT", f"/repos/{plan['fork']}/actions/permissions/workflow",
                  {"default_workflow_permissions": "read", "can_approve_pull_request_reviews": False})
    actions = api.get(f"/repos/{plan['fork']}/actions/permissions")
    if actions.get("enabled") is not True or actions.get("allowed_actions") != "all":
        api.write("PUT", f"/repos/{plan['fork']}/actions/permissions", {"enabled": True, "allowed_actions": "all"})
    permissions = api.get(f"/repos/{plan['fork']}/actions/permissions/workflow")
    actions = api.get(f"/repos/{plan['fork']}/actions/permissions")
    if permissions.get("default_workflow_permissions") != "read" \
            or permissions.get("can_approve_pull_request_reviews") \
            or actions.get("enabled") is not True or actions.get("allowed_actions") != "all":
        raise ProvisionError("fork Actions settings readback failed", failure="settings")
    configured = configure_inherited_workflows(api, plan["fork"], fork["default_branch"])
    if head is None:
        api.write("POST", f"/repos/{plan['fork']}/git/refs", {"ref": f"refs/heads/{DEV_REF}", "sha": plan["base_sha"]})
    elif replaced:
        api.write("PATCH", f"/repos/{plan['fork']}/git/refs/heads/{DEV_REF}",
                  {"sha": plan["base_sha"], "force": True})
    observed = collect.branch_head(api, plan["fork"], DEV_REF)
    expected = head["head"] if plan.get("recorded") else plan["base_sha"]
    if not observed or observed["head"] != expected:
        if head is None or replaced:
            # GitHub serves a ref it has just written from a replica that may
            # not hold it yet: what this pass wrote is unconfirmed, and the
            # next pass reads the branch again before it writes anything.
            raise ProvisionUnconfirmed("the development branch this pass wrote did not read back "
                                       "at the base commit yet")
        raise ProvisionError("fork provisioning branch readback failed", failure="branch_conflict")
    return dict(plan, status="provisioned", fork_id=fork["id"], head_sha=observed["head"],
                replaced_head=replaced, actions_read_only=True,
                enabled_workflows=configured["enabled"], disabled_workflows=configured["disabled"],
                unregistered_unsafe=configured["to_disable"])


# What a pass reports for the one request it worked on.
OUTCOMES = ("provisioned", "failed", "temporary")
# Why a pass failed temporarily, as a closed code.
TEMPORARY = ("read", "unconfirmed", "readback", "error")


def outcome(plan: dict, status: str, *, failure: str | None = None,
            error: BaseException | None = None) -> dict:
    """The outcome of a pass, as the controller folds it. A definite failure
    names its closed code and, for a fork that clashes, what was read of it;
    free text is bounded and only reported. A provisioned fork is not
    described here: the controller reads it back itself. ``replaced_head`` is
    the head the development branch had before the pass moved it to the
    base commit."""
    out = {"contribution_id": plan["contribution_id"], "revision": plan["revision"],
           "base_sha": plan.get("base_sha"), "status": status, "failure": failure,
           "run_id": os.environ.get("GITHUB_RUN_ID")}
    replaced = plan.get("replaced_head")
    if status == "provisioned" and isinstance(replaced, str) and _SHA.fullmatch(replaced):
        out["replaced_head"] = replaced
    if status == "provisioned" and plan.get("unregistered_unsafe"):
        # Unsafe workflows GitHub has not registered yet: recorded, and
        # disabled by a later pass (``effects.DISABLE_WORKFLOWS``).
        out["unregistered_unsafe"] = list(plan["unregistered_unsafe"])
    if error is not None:
        out["reason"] = isolation.clean_text(str(error), 300)
        clash = clean_clash(getattr(error, "clash", None))
        if clash and failure == "fork_mismatch":
            out["clash"] = clash
    return out


def failure_outcome(plan: dict, error: BaseException) -> dict | None:
    """The outcome of a pass that an error ended: ``failed`` for a definite
    failure with its closed code, ``temporary`` for any other, and ``None``
    for a refusal, for which nothing was attempted."""
    if isinstance(error, ProvisionRefused):
        return None
    if isinstance(error, ProvisionError) and not isinstance(error, ProvisionUnconfirmed):
        return outcome(plan, "failed", error=error,
                       failure=error.failure if error.failure in FAILURES else "other")
    code = ("unconfirmed" if isinstance(error, ProvisionUnconfirmed)
            else "read" if isinstance(error, collect.CollectError) else "error")
    return outcome(plan, "temporary", failure=code, error=error)


# The permissions of the two App tokens of a pass. The creation token names
# no repository and writes to none; the fork token is restricted to the fork.
CREATION_PERMISSIONS = {"contents": "read", "repository_creation": "write"}
FORK_PERMISSIONS = {"contents": "write", "workflows": "write", "actions": "write",
                    "administration": "write"}


def _due_order(record: dict) -> tuple[str, str]:
    return record.get("created_at") or "", record["contribution_id"]


def yields(record: dict, others, policy: dict) -> bool:
    """Whether an older request in ``others`` that is due may take the fork
    of ``record``: the tick provisions every tracking issue on its own, and
    two requests never set up the same fork at once. The younger one is
    provisioned once the older left `queued.provisioning`. A request whose
    tracking issue is archived is not provisioned, so none waits for it."""
    names = {name.lower() for name in fork_names(record)}
    return any(not other["tracking_issue"].get("archived")
               and refusal(other, policy) is None and _due_order(other) < _due_order(record)
               and names & {name.lower() for name in fork_names(other)} for other in others)


def run(reader, records, policy: dict, mint, *, sleep=time.sleep,
        others=()) -> dict[str, dict]:
    """Provision every request of ``records`` that is due, oldest first: create its fork when it is absent, set the fork up and
    put the development branch at the base commit. The forks the pass
    creates are created first and waited for together, within one bound
    (``wait_for_forks``). Returns the outcome the controller folds for each
    request, by contribution; a request for which nothing was attempted has
    none.

    Two requests of one pass never develop on the same fork: the later one
    is left for the next pass, which finds the fork used by the first
    (``branch_user``).

    ``mint(permissions, repositories)`` mints an App token, once: the
    creation token once for the pass, and the token of each fork once.
    A token that cannot be minted (``app_token.MintError``) is no outcome:
    it leaves the pass and fails the controller run.

    ``others`` are the committed records of the other tracking issues, which
    this pass does not provision and never takes a fork from
    (``branch_user``, ``yields``)."""
    records, others = list(records), list(others)
    due = sorted((r for r in records
                  if refusal(r, policy) is None and not yields(r, others, policy)),
                 key=_due_order)
    outcomes: dict[str, dict] = {}
    started: list[tuple[dict, bool]] = []
    claimed: set[str] = set()
    # The creation token names no repository: one serves every fork the pass
    # creates, and it is minted once, when the first is created.
    creation = None

    def failed(plan, error):
        if isinstance(error, collect.DryRun):
            # A dry run stopped the request at its first write: nothing was sent.
            outcomes[plan["contribution_id"]] = outcome(plan, "dry_run", error=error)
            return
        result = failure_outcome(plan, error)
        if result is not None:
            outcomes[plan["contribution_id"]] = result

    for record in due:
        plan = {"contribution_id": record["contribution_id"], "revision": record["revision"],
                "base_sha": record["upstream"]["base_sha"]}
        try:
            plan = preflight(reader, record, policy)
            if plan["fork"].lower() in claimed:
                continue
            claimed.add(plan["fork"].lower())
            created = False
            if not plan["recorded"]:
                if plan["create"] and creation is None:
                    creation = WriteApi(mint(CREATION_PERMISSIONS, None))
                plan, created = start(reader, creation if plan["create"] else None, plan)
                plan["used_by"] = branch_user(plan["fork"], plan["contribution_id"],
                                              [*records, *others])
        except app_token.MintError:
            raise
        except Exception as error:  # every other failure is an outcome
            failed(plan, error)
            continue
        started.append((plan, created))
    waited = wait_for_forks(reader, [plan for plan, created in started if created], sleep=sleep)
    for plan, created in started:
        try:
            if created and waited[plan["fork"]] is not None:
                raise waited[plan["fork"]]
            done = initialize(WriteApi(mint(FORK_PERMISSIONS, [plan["fork_name"]])), plan)
        except app_token.MintError:
            raise
        except Exception as error:  # every other failure is an outcome
            failed(plan, error)
            continue
        outcomes[plan["contribution_id"]] = outcome(done, "provisioned")
    return outcomes
