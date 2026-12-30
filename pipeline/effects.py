# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The remote effects the controller makes itself, in its own pass.

Beside the fork and the development branch (``provisioning``), a
contribution needs seven remote effects, and the controller makes each with a
direct GitHub call in the pass in which it is due:

* the development PR of a published head that has none
  (``dev_pr.open_pr``, row ``open_development_pr``);
* CI started on a recorded development PR whose head got no workflow run
  (``dev_pr.bootstrap_ci``, recorded beside the table);
* a workflow the series changes, disabled at an earlier head and safe at the
  recorded one, enabled and started on the development PR (the same call,
  recorded the same way);
* a workflow that must not run on the fork and that GitHub had not registered
  when the fork was set up, disabled once GitHub has registered it
  (``provisioning.disable_workflows``, recorded beside the table);
* the rerun of interrupted CI jobs that ``rerun_interrupted_ci`` asked for
  (``ci_rerun.rerun_interrupted``, recorded beside the table);
* the upstream branch, rebuilt from the reviewed series and pushed under an
  exact-head lease (``handoff.build_upstream_branch``, row
  ``confirm_clean_head``);
* the submission package comment (``handoff.post_package``, row
  ``confirm_submission_package``).

Every effect is "read, then write if absent, then read back", in one
function. It reads first: the PR by its marker, the branch by its head, the
comment by its marker, the run by its attempt number. What already exists
and matches is recorded and nothing is written. Otherwise it writes, reads
back, and reports ``confirmed`` only on a matching read-back. A failed or
unclear call is the outcome ``failed``: the controller takes no row for it
and counts the pass in `github_failures`, and the next pass starts again from
the read, so nothing is ever repeated blindly. A failed outcome says whether
the fork token was obtained (``wrote``): a CI start or a rerun that failed
before it wrote nothing and is not spent. A failed read of the development
branch, before a development PR is known to be due, is no outcome, and
neither is one of the fork's workflows before one is known to be startable.

The pass works on the records as the tick left them once it folded what it
read, and before it decides the next work, like the provisioning pass. It
makes at most one effect per contribution, and none
for a paused contribution or under a read-only policy. The fork token of an
effect is minted by the controller from the fork organization's App,
restricted to the one fork, once, and only when the effect needs it: once a
published head is found without its development PR (the effect configures
the inherited workflows of the fork with it, then opens or adopts the PR),
and for the other effects just before the first write, so that one that
finds everything in place mints nothing. A token
that cannot be minted (``app_token.MintError``) is the outcome ``failed`` of
that one effect, with an ``App token`` error annotation: the mint is not
tried again in the pass, the workflow token is never used in its place, and
the pass goes on with the other contributions. The package comment is posted with the control App token
of the controller job.

``run`` returns the outcomes by contribution; ``controller`` folds them.
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta
from typing import Any, Callable

from pipeline import (
    app_token,
    collect,
    dev_pr,
    engine,
    handoff,
    isolation,
    lifecycle,
    provisioning,
)
from pipeline.branches import DEV_REF
from scripts import ci_rerun

# The permissions of the fork token of an effect, restricted to the one
# fork: it pushes the upstream branch (contents, and workflows when the
# series changes workflow files), opens and reopens the development PR,
# and enables, dispatches and reruns workflows (actions).
FORK_PERMISSIONS = {"contents": "write", "workflows": "write", "pull_requests": "write",
                    "actions": "write"}

# The minutes a development PR head may show no workflow run before the
# controller starts CI on it (closing and reopening the PR), once per head;
# `observe_ci` asks a human after `lifecycle.HEAD_CI_START_HOURS`.
CI_BOOTSTRAP_MINUTES = 20

DEVELOPMENT_PR = "development_pr"
CI_BOOTSTRAP = "ci_bootstrap"
CI_WORKFLOWS = "ci_workflows"
DISABLE_WORKFLOWS = "disable_workflows"
CI_RERUN = "ci_rerun"
UPSTREAM_BRANCH = "upstream_branch"
SUBMISSION_PACKAGE = "submission_package"

# The effects whose ``reader`` only finds out whether they are due: their
# client (``dev_pr``) reads GitHub again before it writes.
FOUND_DUE_BY_A_READ = (DEVELOPMENT_PR, CI_BOOTSTRAP, CI_WORKFLOWS, DISABLE_WORKFLOWS)

# What an outcome says: the effect exists and was read back; a call failed
# or its read-back did not match; nothing applies any more; the reviewed
# series does not rebuild or the lease conflicts; the branch may not be
# written; the upstream branch moved off the clean head.
CONFIRMED, FAILED, STALE = "confirmed", "failed", "stale"
REPAIR, BLOCKED, MOVED = "repair", "blocked", "moved"
# An effect a dry run stopped at its first write (`collect.DryRun`): never
# folded and never charged.
DRY_RUN = "dry_run"

# The handoff effect of each step of `handoff.preparing` that makes one: the
# rewrite is a task and the tests are observed.
HANDOFF_EFFECTS = {lifecycle.STEP_UPSTREAM_BRANCH: UPSTREAM_BRANCH,
                   lifecycle.STEP_PACKAGE: SUBMISSION_PACKAGE}


def handoff_effect(record: dict) -> str | None:
    """The effect the step of `handoff.preparing` that is due for ``record``
    makes, or ``None``: the upstream branch once a rewrite is accepted, the
    submission package once the tests of the clean head passed."""
    if engine.state_key(record) != lifecycle.SUBMISSION_PREPARING:
        return None
    return HANDOFF_EFFECTS.get(lifecycle.submission_step(record))


def calls_spent(record: dict, policy: dict) -> bool:
    """Whether `github_failures` is exhausted for the record: no effect that
    charges it is attempted, and the tick takes the row into the human
    wait."""
    ctx = engine.Context(record, engine.state_key(record), policy, "")
    return engine.remains("github_failures", ctx) is False


def pr_head_due(record: dict, branch_head: str | None) -> str | None:
    """The published head whose development PR is opened before CI is
    awaited, or ``None``, from the head the pass read on `riscv64-dev`: in
    `development.agent_running`, a head on the branch other than the
    recorded one (the commit the worker run pushed; its Result is folded
    once the PR is recorded); in `development.fix_needed`, the head on the
    branch (else the recorded one) when it is not the base; in
    `development.waiting_ci`, which requires the PR, the head of a record
    that waits for CI without one (a loaded record the invariant heals).
    Only a record without a PR has one."""
    fork = record.get("fork") or {}
    if fork.get("pr_number") is not None or not fork.get("repository_id"):
        return None
    state = engine.state_key(record)
    base = record["upstream"].get("base_sha")
    if state == "development.agent_running":
        return branch_head if branch_head and branch_head != fork.get("head_sha") \
            and branch_head != base else None
    if state in ("development.fix_needed", "development.waiting_ci"):
        head = branch_head or fork.get("head_sha")
        return head if head and head != base else None
    return None


def _waited(record: dict, now: datetime, minutes: int) -> bool:
    try:
        return now - datetime.fromisoformat(record["updated_at"]) >= timedelta(minutes=minutes)
    except (KeyError, TypeError, ValueError):
        return False


def bootstrap_due(record: dict, now: datetime) -> bool:
    """Whether the controller may start CI on the recorded development PR:
    the record waits for CI on a recorded PR, holds no CI evidence, did not
    change for ``CI_BOOTSTRAP_MINUTES``, and CI was not started on this head
    before. Whether a workflow run exists for the head is read by the
    effect."""
    fork = record.get("fork") or {}
    return engine.state_key(record) == "development.waiting_ci" \
        and fork.get("pr_number") is not None and bool(fork.get("head_sha")) \
        and not record.get("last_ci_evidence_id") \
        and record.get("ci_bootstrap_head") != fork["head_sha"] \
        and ci_rerun.pending(record) is None \
        and _waited(record, now, CI_BOOTSTRAP_MINUTES)


# The states in which CI of the development head is observed, so a workflow
# enabled there is read: a failure of it at the submission gate returns the
# contribution to a repair.
WORKFLOW_STATES = ("development.waiting_ci", "handoff.awaiting_submission")


def workflows_due(record: dict, policy: dict) -> bool:
    """Whether the pass, for a record with no effect ``due``, reads the fork
    for a disabled workflow that may run at the recorded head
    (``provisioning.startable_workflows``): the record is in one of
    ``WORKFLOW_STATES`` on a recorded PR, asks for no rerun, and CI was not
    started on this head before. The head may have CI runs and evidence of
    other workflows."""
    if policy.get("read_only", True) or record.get("paused"):
        return False
    fork = record.get("fork") or {}
    return bool(fork.get("name") and fork.get("repository_id")) \
        and engine.state_key(record) in WORKFLOW_STATES \
        and fork.get("pr_number") is not None and bool(fork.get("head_sha")) \
        and bool(record["upstream"].get("base_sha")) \
        and record.get("ci_bootstrap_head") != fork["head_sha"] \
        and ci_rerun.pending(record) is None


def disable_due(record: dict, policy: dict) -> bool:
    """Whether the pass, for a record with no effect ``due``, reads the fork
    for the workflows still to be disabled (`workflows_to_disable`)."""
    if policy.get("read_only", True) or record.get("paused") \
            or record["phase"] in lifecycle.TERMINAL:
        return False
    fork = record.get("fork") or {}
    return bool(fork.get("name") and fork.get("repository_id")
                and record.get("workflows_to_disable"))


def due(record: dict, policy: dict, now: datetime, *, evidence: dict | None = None,
        package: bool = True) -> str | None:
    """The effect the pass may make for the record, before any read, or
    ``None``. A development PR is decided by a read of the branch
    (``pr_head_due``), so every record that could need one is named."""
    if policy.get("read_only", True) or record.get("paused"):
        return None
    state = engine.state_key(record)
    fork = record.get("fork") or {}
    if not fork.get("name") or not fork.get("repository_id"):
        return None
    if ci_rerun.pending(record) is not None and ci_rerun.watches_interrupted(record):
        # A rerun asked for in a state the record has left is not made: the
        # effect of the state it is in now is.
        return CI_RERUN
    if state in dev_pr.OPEN_STATES and fork.get("pr_number") is None:
        if calls_spent(record, policy) or (
                state == "development.fix_needed" and engine.task_total_spent(record, policy)):
            return None
        return DEVELOPMENT_PR
    if bootstrap_due(record, now):
        return CI_BOOTSTRAP
    effect = handoff_effect(record)
    if effect is not None:
        if calls_spent(record, policy) or not record.get("handoff_approval"):
            return None
        if effect == UPSTREAM_BRANCH:
            # An expired rewrite leads back to a fresh one
            # (`expire_submission_rewrite`), which the tick takes.
            if handoff.rewrite_expired(record, evidence or {}, now):
                return None
            return UPSTREAM_BRANCH
        return SUBMISSION_PACKAGE if package else None
    return None


def _outcome(record: dict, effect: str, status: str, **values: Any) -> dict:
    return {"effect": effect, "status": status, "contribution_id": record["contribution_id"],
            "revision": record["revision"], "state": engine.state_key(record), **values}


def _failed(record: dict, effect: str, error: BaseException, **values: Any) -> dict:
    if isinstance(error, collect.DryRun):
        # A dry run stopped the effect at its first write: nothing was sent.
        values.pop("wrote", None)
        return _outcome(record, effect, DRY_RUN, reason=str(error), **values)
    if isinstance(error, app_token.MintError):
        # Minted once and never replaced by another token: the effect failed
        # for this contribution, and the others are still reconciled.
        print(f"::error title=App token::minting the fork token of "
              f"{record['contribution_id']} failed; its effect {effect} is not made and "
              f"the workflow token is never used in its place: {error}", file=sys.stderr)
    return _outcome(record, effect, FAILED,
                    reason=isolation.clean_text(f"{type(error).__name__}: {error}", 300),
                    **values)


def _once(mint: Callable[[dict, list[str]], str], fork: str) -> Callable[[], str]:
    """The fork token of one effect: minted at its first use, for the one
    fork, and never a second time. ``token.held`` is empty until the mint
    succeeded: an effect that failed without a token wrote nothing."""
    held: list[str] = []

    def token() -> str:
        if not held:
            held.append(mint(FORK_PERMISSIONS, [fork.split("/", 1)[1]]))
        return held[0]

    token.held = held
    return token


def _development_pr(record: dict, reader, token: Callable[[], str]) -> dict | None:
    fork = record["fork"]
    try:
        found = collect.branch_head(reader, fork["name"], DEV_REF)
    except collect.CollectError:
        # No PR is known to be due: nothing was attempted, and the next
        # pass reads again.
        return None
    head = pr_head_due(record, (found or {}).get("head"))
    if head is None:
        return None
    try:
        done = dev_pr.open_pr(record, head, token())
    except Exception as error:  # the failed call names the head it was for
        return _failed(record, DEVELOPMENT_PR, error, head=head)
    return _outcome(record, DEVELOPMENT_PR, CONFIRMED, head=head,
                    pr_number=int(done["pr_number"]), adopted=bool(done.get("adopted")),
                    details={k: done[k] for k in ("enabled_workflows", "disabled_workflows",
                                                  "superseded_prs", "deleted_branches",
                                                  "kept_branches") if done.get(k)})


def _ci_bootstrap(record: dict, reader, token: Callable[[], str]) -> dict | None:
    fork = record["fork"]
    head = fork["head_sha"]
    # Only a `pull_request` run is a CI start: a `push` run of another
    # workflow (a lint on every branch) leaves the PR workflows untested.
    runs = (reader.get(f"/repos/{fork['name']}/actions/runs?head_sha={head}"
                       f"&event=pull_request&per_page=1") or {}).get("workflow_runs")
    if runs:
        return None
    done = dev_pr.bootstrap_ci(record, token())
    return _outcome(record, CI_BOOTSTRAP, CONFIRMED, head=head, reopened=done["reopened"])


def _ci_workflows(record: dict, reader, token: Callable[[], str]) -> dict | None:
    fork, upstream = record["fork"], record["upstream"]
    try:
        startable = provisioning.startable_workflows(
            reader, fork["name"], upstream["base_sha"], fork["head_sha"], upstream["base_ref"])
    except collect.CollectError:
        # No workflow is known to be startable: nothing was attempted, and
        # the next pass reads again.
        return None
    if not startable:
        return None
    done = dev_pr.bootstrap_ci(record, token(), enable=True)
    return _outcome(record, CI_WORKFLOWS, CONFIRMED, head=fork["head_sha"],
                    reopened=done["reopened"], enabled_workflows=done["enabled_workflows"])


def _disable_workflows(record: dict, reader, token: Callable[[], str]) -> dict | None:
    fork, waiting = record["fork"]["name"], record["workflows_to_disable"]
    try:
        unsafe, inactive = provisioning.registered_to_disable(reader, fork, waiting)
    except collect.CollectError:
        # Nothing was attempted, and the next pass reads again.
        return None
    if not unsafe and not inactive:
        return None
    disabled = provisioning.disable_workflows(
        provisioning.WriteApi(token=token()), fork, unsafe) if unsafe else []
    # One that does not read back inactive yet stays to be disabled.
    done = {*inactive, *disabled}
    return _outcome(record, DISABLE_WORKFLOWS, CONFIRMED, disabled_workflows=disabled,
                    workflows_to_disable=[path for path in waiting if path not in done])


def _ci_rerun(record: dict, reader, token: Callable[[], str], evidence: dict,
              sleep: Callable[[float], None] | None) -> dict:
    kwargs = {} if sleep is None else {"sleep": sleep}
    receipt = ci_rerun.rerun_interrupted(record, evidence, read_api=reader, mint=token, **kwargs)
    head = record["ci_rerun"]["head_sha"]
    if receipt["status"] == "rerun":
        return _outcome(record, CI_RERUN, CONFIRMED, head=head, runs=receipt["runs"])
    if receipt["status"] == "stale":
        return _outcome(record, CI_RERUN, STALE, head=head, reason="the rerun is stale")
    return _outcome(record, CI_RERUN, FAILED, head=head, wrote=bool(token.held),
                    reason=f"the rerun is {receipt['status']}")


def _upstream_branch(record: dict, reader, token: Callable[[], str], evidence: dict,
                     sleep: Callable[[float], None] | None) -> dict:
    try:
        done = handoff.build_upstream_branch(record, evidence, read_api=reader, mint=token,
                                             wait=sleep)
    except handoff.HandoffInvalid as error:
        return _outcome(record, UPSTREAM_BRANCH, REPAIR,
                        reason=isolation.clean_text(error, 300))
    except handoff.HandoffBlocked as error:
        return _outcome(record, UPSTREAM_BRANCH, BLOCKED,
                        reason=isolation.clean_text(error, 300))
    return _outcome(record, UPSTREAM_BRANCH, CONFIRMED, clean_head=done["clean_head"],
                    series_head=done.get("series_head"), written=done["written"],
                    ci_dispatch=handoff.ci_dispatch_record(record, done))


def _submission_package(record: dict, reader, evidence: dict, issue_api) -> dict:
    try:
        done = handoff.post_package(record, evidence, read_api=reader, issue_api=issue_api)
    except handoff.HandoffMoved as error:
        return _outcome(record, SUBMISSION_PACKAGE, MOVED,
                        reason=isolation.clean_text(error, 300))
    return _outcome(record, SUBMISSION_PACKAGE, CONFIRMED, comment_id=done["comment_id"],
                    comment_url=done["comment_url"], existing=done["existing"])


def run_one(record: dict, effect: str, *, reader, evidence: dict,
            mint: Callable[[dict, list[str]], str], issue_api=None,
            sleep: Callable[[float], None] | None = None) -> dict | None:
    """Make ``effect`` for ``record`` and return its outcome, or ``None``
    when the read found nothing to do. Every failure is an outcome, a
    failed mint included: no exception leaves."""
    token = _once(mint, record["fork"]["name"])
    try:
        if effect == DEVELOPMENT_PR:
            return _development_pr(record, reader, token)
        if effect == CI_BOOTSTRAP:
            return _ci_bootstrap(record, reader, token)
        if effect == CI_WORKFLOWS:
            return _ci_workflows(record, reader, token)
        if effect == DISABLE_WORKFLOWS:
            return _disable_workflows(record, reader, token)
        if effect == CI_RERUN:
            return _ci_rerun(record, reader, token, evidence, sleep)
        if effect == UPSTREAM_BRANCH:
            return _upstream_branch(record, reader, token, evidence, sleep)
        if effect == SUBMISSION_PACKAGE:
            return _submission_package(record, reader, evidence, issue_api)
    except lifecycle.TransitionError as error:
        # The record does not hold what the effect needs (no accepted
        # rewrite of the approved head): nothing was attempted.
        return _outcome(record, effect, STALE, reason=isolation.clean_text(error, 300))
    except Exception as error:  # every other failure is an outcome
        return _failed(record, effect, error, wrote=bool(token.held))
    raise ValueError(f"unknown effect {effect!r}")


def run(reader, records, evidence: dict, policy: dict,
        mint: Callable[[dict, list[str]], str], *, now: datetime, issue_api=None,
        sleep: Callable[[float], None] | None = None, status=None) -> dict[str, dict]:
    """For every contribution of ``records``, the one effect that is due,
    made and read back. Returns the outcomes by contribution id.

    ``status`` (``collect.ReadOnce``) answers the reads that only find
    out whether an effect is due (``FOUND_DUE_BY_A_READ``), which the tick
    made already; what decides a write is read from ``reader``.

    ``mint(permissions, repositories)`` mints the fork token of an effect,
    once. ``issue_api`` posts the submission package (a
    ``status_ledger.Api`` with the control App token of the controller job);
    without it no package is posted in this pass."""
    outcomes: dict[str, dict] = {}
    for record in records:
        effect = due(record, policy, now, evidence=evidence, package=issue_api is not None)
        # Without one, the first of these whose read finds something to do.
        for effect in [effect] if effect is not None else [
                *([DISABLE_WORKFLOWS] if disable_due(record, policy) else []),
                *([CI_WORKFLOWS] if workflows_due(record, policy) else [])]:
            outcome = run_one(record, effect, reader=status if status is not None
                              and effect in FOUND_DUE_BY_A_READ else reader, evidence=evidence,
                              mint=mint, issue_api=issue_api, sleep=sleep)
            if outcome is not None:
                outcomes[record["contribution_id"]] = outcome
                break
    return outcomes
