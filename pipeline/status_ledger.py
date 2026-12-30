# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Append concise App-authored lifecycle entries to tracking issues, for the
events that need a human."""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from pathlib import Path
from typing import NamedTuple

from pipeline import (
    collect,
    commands,
    comment_links,
    engine,
    isolation,
    lifecycle,
    provisioning,
    release,
    schemas,
)
from pipeline.common import CONTROL_REPO, contribution_file_id

# The pending action of a provisioning pass that failed definitely (`controller`).
PROVISIONING_FAILED = lifecycle.PROVISIONING_FAILED
# The pending action of the provisioning wait after temporary failures spent
# `github_failures`.
PROVISIONING_EXHAUSTED = lifecycle.PROVISIONING_EXHAUSTED
# One verb, `exhaust_github_failures`, records the exhaustion of failed
# GitHub calls and reads for every step; its event names what kept failing
# (`details.pending_human_action`). An event written before the counters
# were merged names it by its verb.
GITHUB_EXHAUSTION = "exhaust_github_failures"
HISTORIC_GITHUB_EXHAUSTIONS = {
    "exhaust_source_reads": lifecycle.BASE_BRANCH_UNAVAILABLE,
    "require_upstream_access": lifecycle.UPSTREAM_UNAVAILABLE,
    "exhaust_development_pr_launches": lifecycle.DEVELOPMENT_PR_NOT_OPENED,
    "exhaust_upstream_branch_retries": "upstream_branch_failed",
    "exhaust_comment_retries": "submission_comment_failed",
}
# The kinds this module gives the exhaustion of failed reads, which is
# worded in plain words: of the base branch, and of the repository itself.
READS_EXHAUSTED = f"{GITHUB_EXHAUSTION}/{lifecycle.BASE_BRANCH_UNAVAILABLE}"
REPOSITORY_EXHAUSTED = f"{GITHUB_EXHAUSTION}/{lifecycle.UPSTREAM_UNAVAILABLE}"


def failed_step(event: dict) -> str | None:
    """The pending action an `exhaust_github_failures` event recorded: what
    kept failing. ``None`` for any other event."""
    if lifecycle.current_name(event["kind"]) != GITHUB_EXHAUSTION:
        return None
    named = (event.get("details") or {}).get("pending_human_action")
    return named if isinstance(named, str) else HISTORIC_GITHUB_EXHAUSTIONS.get(event["kind"])


def _kind(event: dict) -> str:
    """The current verb of an event; the exhaustion of failed reads of the
    upstream is told apart by what could not be read (``READS_EXHAUSTED``,
    ``REPOSITORY_EXHAUSTED``)."""
    kind = lifecycle.current_name(event["kind"])
    step = failed_step(event)
    return f"{kind}/{step}" if step in UNAVAILABLE_PENDING else kind


class LedgerError(ValueError):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


# --------------------------------------------------------------------------
# Wording
#
# The text of an entry is generated from the lifecycle table: the row the
# event took (its verb, its trigger, the guards that state why, and its
# description), the state it leads to (its description), and the pending
# human action the row records. What the event observed (a head, a link the
# pipeline recorded, an error, a quoted comment) is added as bounded,
# quoted data; untrusted text never renders as Markdown.

# Guards every command or stop row states that say nothing about why the row
# was taken.
GENERIC_GUARDS = frozenset({
    lifecycle.ALWAYS, lifecycle.EXACT_REVISION, lifecycle.ANY_REVISION, lifecycle.NOT_PAUSED,
    "not terminal", "paused",
})
TRIGGERS = {
    lifecycle.Trigger.COMMAND: "by the command {command}",
    lifecycle.Trigger.OBSERVATION: "by observation",
    lifecycle.Trigger.RESULT: "by the Result of a requested task",
    lifecycle.Trigger.TICK: "by the controller",
}
# Events the pipeline records outside the table, and earlier kinds that stay
# in the event logs.
RECORDED_KINDS = {
    "intake:accepted": "Accepted the labeled request.",
    "intake:label_removed": ("Cancelled intake because the request label was removed before "
                             "task admission."),
    "command:authorize-followup": "Recorded the authorized follow-up of this merged contribution.",
    "development_pr_created": "Created and verified the same-fork development PR.",
    "record_renamed_upstream_wait_ended": ("Ended the wait for the renamed upstream repository: "
                                           "the contribution follows its new name and continues "
                                           "with the step that was due."),
    "record_state_renamed": ("Recorded this contribution under the current name of its state. "
                             "Its revision and evidence are unchanged."),
    "ci_rerun_recorded": ("Read back the new attempt of the CI runs rerun on the exact head for the "
                          "interrupted jobs."),
    "record_fields_migrated": ("Recorded this contribution in the strict record schema: missing "
                               "fields are added with the values the pipeline read for them, and "
                               "the retired `blocked_reason`, `next_poll_at`, and the fence of the "
                               "CI run a rerun answered are removed. Its state, revision, and "
                               "evidence are unchanged."),
    "record_rejections_refunded": ("Returned the `no_progress` charges of proposals that the "
                                   "worker gate and the publisher rejected for contradicting "
                                   "checks of the changed files, and, when only those charges "
                                   "had parked this contribution, returned it to repair; the automatic "
                                   "refresh those rejections used is returned too."),
    "record_plan_gate_charges_refunded": (
        "Returned the retries that the research gate caused while it could not read the task "
        "of the planning run: the planner succeeded and its run failed in the gate, so the "
        "attempts it was charged are the pipeline's. When only those charges had made this "
        "contribution wait for a human, it is due for planning again; no human action is "
        "needed."),
    "record_clarification_recovered": (
        "Returned the charges of rejections that folded a question of the agent for a human "
        "and moved this contribution to the wait for the "
        "answer: the pipeline once folded `needs_clarification` as a rejected proposal, so "
        "the question was never shown to a person and the repairs that followed could not "
        "change anything. The question is stored as evidence and posted on this issue."),
    "record_claim_denied_charges_refunded": (
        "Returned the retries that the pipeline caused while the MCP gateway kept the agent "
        "from completing its run: the runs could not complete their task, so the attempts "
        "they were charged are the pipeline's. When only those charges had made "
        "this contribution wait for a human, it is due for its task again; no human action is "
        "needed."),
    "record_development_questions_released": (
        "Released the questions on the development PR that the pipeline once recorded as "
        "explanation-only inquiries, which nothing answered: the next observation reads them "
        "as review feedback, and the agent answers them on the development PR. The revision and "
        "evidence are unchanged; no human action is needed."),
    "record_branches_migrated": (
        "Moved this contribution to the fork's `riscv64-dev` branch: every fork now develops on "
        "`riscv64-dev` into the branch named like the upstream base. A pull request cannot "
        "change its branch, so the pipeline creates `riscv64-dev` at the same head, opens a new "
        "development PR, closes the old one with a link to it, and deletes the old branches; "
        "no human action is needed."),
    "record_ci_wait_resumed": (
        "Returned this contribution to the CI wait: GitHub started no workflow run for its "
        "head, and the pipeline now starts CI on such a head itself by closing and reopening "
        "the development PR. It asks again if CI still does not start; no human action is "
        "needed."),
    "record_release_observation_resumed": (
        "Returned this contribution to the release wait: it names no release contract, so its "
        "release is observed on its own channel, the PyPI release of its distributions or, with "
        "none, the GitHub release of the upstream repository, after the merge and containing "
        "the merge commit, with a linux riscv64 wheel or asset. The pipeline reads the releases "
        "on every run; no human action is needed."),
    "record_series_requirements_superseded": (
        "Dropped from the pending feedback the series requirements measured against a plan "
        "that a later plan replaced: the head is measured against the current plan when CI "
        "passes on it. A question a worker asked about those requirements is closed; no human "
        "action is needed."),
    "record_fork_renamed": ("Recorded the fork of this contribution under its current name, "
                            "`riseproject-upstreaming/<owner>--<repo>`, to which it was renamed. "
                            "Its state, revision, and evidence are unchanged; no human action is "
                            "needed."),
    "record_names_migrated": ("Recorded this contribution under the current names (the "
                              "planning phase and its plan, or the requested task). Its state, "
                              "revision, and evidence are unchanged."),
}


def _transition(verb: str, source: str) -> lifecycle.Transition | None:
    """The row ``verb`` takes from ``source``, or ``None``."""
    try:
        return engine.resolve(source, verb)[0]
    except lifecycle.TransitionError:
        return None


def _sentence(text: str) -> str:
    text = text.strip()
    return text if text.endswith((".", ":")) else text + "."


def _pending(verb: str, t: lifecycle.Transition, target: str, record: dict) -> str | None:
    """The pending human action the row records: the value the table names,
    else the one the record holds in the state the row led to."""
    for entry in t.effects.sets:
        name, literal, value = entry.partition("=")
        if name == "pending_human_action" and literal:
            return value
    if engine.state_key(record) == target and target in engine.HUMAN_WAITS:
        return (record.get("pending_human_action") or {}).get("kind")
    return None


def table_message(event: dict, record: dict) -> str | None:
    """The wording of an event of the table, generated from the row it took
    and the state it led to; ``None`` for an event outside the table."""
    details = event.get("details") or {}
    # An event written before the plan rename names the historic verb and
    # states (``lifecycle.HISTORIC_NAMES``).
    source = lifecycle.current_name(details.get("from_state"))
    target = lifecycle.current_name(details.get("to_state"))
    verb = lifecycle.current_verb(details.get("verb") or event["kind"], source)
    if source not in lifecycle.LIFECYCLE or target not in lifecycle.LIFECYCLE:
        return None
    t = _transition(verb, source)
    if t is None:
        return None
    reasons = [g for g in t.guard if g not in GENERIC_GUARDS]
    how = TRIGGERS[t.trigger].format(command=f"`{t.command}`" if t.command else "")
    text = f"`{verb}` {how}" + (f": {'; '.join(reasons)}." if reasons else ".")
    if t.description:
        text += " " + _sentence(t.description)
    state = lifecycle.LIFECYCLE[target]
    if target != source:
        text += f" Now `{target}`: {_sentence(state.description)}"
    else:
        text += f" The contribution stays in `{target}`: {_sentence(state.description)}"
    pending = _pending(verb, t, target, record)
    if pending and target in engine.HUMAN_WAITS:
        text += f" Pending human action: `{_quotable(pending)}`."
    if t.charges:
        text += " Charged: " + ", ".join(f"`{c}`" for c in t.charges) + "."
    return text


def submit_command(revision: int, head: str) -> str:
    return f"/upstreaming submit-upstream revision={revision} head={head}"


# The events whose entry asks for upstream submission, bound to the revision
# and head the event recorded: the nomination, a reminder at the gate, and
# the earlier migration into the gate.
SUBMISSION_REQUESTS = ("nominate_for_handoff", "record_reminder", "handoff_wait_migrated")


def _submission_request(event: dict) -> str | None:
    """The `submit-upstream` command of an entry that asks for upstream
    submission, bound to the revision and head the event recorded."""
    details = event.get("details") or {}
    if event["kind"] not in SUBMISSION_REQUESTS:
        return None
    if event["kind"] == "record_reminder" \
            and details.get("from_state") != "handoff.awaiting_submission":
        return None
    bound = details.get("bound_to") or details
    head, revision = bound.get("head"), bound.get("revision")
    if not isinstance(head, str) or not re.fullmatch(r"[0-9a-f]{40}", head) \
            or not isinstance(revision, int):
        return None
    return submit_command(revision, head)


# What `isolation.clean_text` is given as its bound when a text is shown:
# larger than any text the ledger stores, so nothing is cut.
WHOLE = 1 << 20


def _quotable(text) -> str:
    """Untrusted text as one whole line that cannot close a quote, open an
    HTML comment, or carry a credential. It is never cut: what the pipeline
    records is bounded where it is stored."""
    body = isolation.clean_text(text or "", WHOLE)
    return body.replace("<!--", "").replace("-->", "").replace("`", "'")


def _link(url) -> str | None:
    """A GitHub URL the pipeline recorded, or ``None``."""
    url = str(url or "")
    return url if url.startswith("https://github.com/") and not any(c in url for c in " ()<>[]") \
        else None


# A PyPI project name and a version, as they stand in a PyPI address.
_PYPI_PART = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+!-]*")


def _release_links(details: dict) -> list[str]:
    """Each release a `verify_release` event names, linked to its page: the
    GitHub release the event recorded, else the PyPI page of that version of
    the distribution. A release with no valid address is named unlinked."""
    releases = details.get("releases")
    out = []
    for name, version in sorted(releases.items()) if isinstance(releases, dict) else ():
        if details.get("channel") == release.GITHUB_RELEASE:
            url = _link(details.get("release_url"))
        else:
            url = f"https://pypi.org/project/{name}/{version}/" if all(
                _PYPI_PART.fullmatch(str(part)) for part in (name, version)) else None
        text = f"`{_quotable(name)} {_quotable(version)}`"
        out.append(comment_links.link(url, text) if url else text)
    return out


def _head(value) -> str:
    return f"`{_quotable(value)}`"


def _development_pr_guidance(details: dict) -> str:
    """What a human does once the controller could not open the development
    PR of a published head. Only trusted values are named: the count of
    failed calls; no PR body or log text."""
    calls = details.get("github_failures", details.get("github_calls"))
    spent = (f" after {calls} tries" if isinstance(calls, int) and not isinstance(calls, bool)
             else "")
    return (f"The controller could not open the development PR and read it back{spent}. Read "
            "the failed `Controller` runs of the control repository, correct the cause (for "
            "example, close a pull request open from the development branch that is not this "
            "contribution's), then post `/upstreaming resume`.")


# What failed temporarily in a provisioning pass, for each closed code: fixed
# sentences, never text from the pass.
PROVISIONING_TEMPORARY_GUIDANCE = {
    "read": "GitHub could not be read.",
    "unconfirmed": "A write to GitHub got no definite answer, or the new fork did not answer "
                   "in time.",
    "readback": "The fork or its development branch could not be read back.",
    "error": "The provisioning pass ended with an unexpected error.",
}


def _provisioning_exhausted_guidance(details: dict) -> str:
    """What a human does once the temporary failures of the provisioning
    pass spent `github_failures`. Only trusted values are named: the count
    and the closed code of the last failure; no workflow log text."""
    attempts = details.get("attempts")
    spent = (f" {attempts} times" if isinstance(attempts, int)
             and not isinstance(attempts, bool) else " repeatedly")
    failure = details.get("failure")
    cause = PROVISIONING_TEMPORARY_GUIDANCE.get(failure if isinstance(failure, str) else "", "")
    return (f"The controller could not set up the fork{spent}."
            + (f" Last cause: {cause}" if cause else "")
            + " Read the latest `Controller` runs of the control repository and correct the "
            "cause, then post `/upstreaming resume`. To stop instead, post `/upstreaming park`.")


# What a human corrects for each closed failure code a provisioning pass
# reports: fixed sentences, never text from the pass.
PROVISIONING_FAILURE_GUIDANCE = {
    "source_changed": "The upstream repository or its base commit no longer has the identity "
                      "the request is bound to.",
    "fork_mismatch": "The fork under `riseproject-upstreaming` is not the bound upstream's fork, "
                     "changed identity, or disappeared after it was recorded.",
    "branch_conflict": "The development branch on the fork is the development branch of another "
                       "contribution, is gone, or does not read back at the expected commit.",
    "settings": "The fork's Actions settings could not be set to read-only CI, or its workflows "
                "stay unregistered.",
    "workflows": "The fork's inherited workflows could not be listed or read.",
    "write_refused": "GitHub refused a write of the provisioning App to the fork.",
    "other": "The provisioning pass failed definitely for another reason.",
}


def _provisioning_failure_guidance(details: dict) -> str:
    """What a human does once the provisioning pass reported a definite
    failure. Only the closed failure code is named; never the pass's own
    reason or workflow log text."""
    failure = details.get("failure")
    # A reminder repeats the wait and carries no code: it names no cause.
    cause = "" if failure is None else PROVISIONING_FAILURE_GUIDANCE.get(
        failure if isinstance(failure, str) else "", PROVISIONING_FAILURE_GUIDANCE["other"]) + " "
    return (f"{cause}Read the `Controller` run of the control repository that reported the "
            "failure, correct the cause, then post `/upstreaming resume`, or `/upstreaming park`.")


def _observed(event: dict, record: dict | None = None) -> str:
    """What the event observed, as bounded data: heads, links the pipeline
    recorded, the upstream pull request, a mismatch, release data."""
    details = event.get("details") or {}
    kind = _kind(event)
    state = lifecycle.current_name(details.get("from_state"))
    parts = []
    if kind == "confirm_clean_head":
        how = ("it already resolved to that head; nothing was written"
               if not details.get("written") else
               f"replaced {_head(details.get('replaced'))} under the exact-head lease"
               if details.get("replaced") else "created")
        parts.append(f"Clean head of the upstream branch: {_head(details.get('head'))} ({how}).")
    if kind == "provision_fork" and details.get("replaced_head"):
        parts.append("The development branch was moved to the base commit; an earlier generation "
                     f"left it at {_head(details['replaced_head'])}.")
    if kind == "provision_fork" and details.get("workflows_to_disable"):
        parts.append("Fork workflows that must not run and that GitHub has not registered yet, "
                     "disabled once it has: "
                     + ", ".join(f"`{path}`" for path in details["workflows_to_disable"][:10])
                     + ".")
    if kind == "accept_clean_head_ci":
        clean = details.get("clean_head") or details.get("head")
        parts.append(f"Clean head: {_head(clean)}; CI of {_head(details.get('head'))}.")
    if kind == "require_head_ci" and details.get("silent_hours"):
        parts.append(f"No workflow run exists for {_head(details.get('head'))} "
                     f"{_quotable(details['silent_hours'])} hours after its development PR "
                     "showed it. " + " ".join(_silent_ci_bullets(details)) + " Correct the "
                     "cause (enable or gate the workflow, or its trigger), then post "
                     "`/upstreaming resume`, or `/upstreaming park`.")
    elif kind == "require_head_ci":
        problems = "; ".join(f"`{_quotable(p)}`" for p in (details.get("problems") or [])
                             if isinstance(p, str))
        parts.append(f"CI on {_head(details.get('head'))} is complete and establishes no "
                     f"verdict: {problems or 'no problem recorded'}. Correct the cause (the "
                     "recorded contract, the workflow, or the CI run), then post "
                     "`/upstreaming resume`, or `/upstreaming park`.")
    if kind == "verify_upstream_pr":
        link = _link(details.get("url"))
        number = _quotable(details.get("pr_number"))
        pr = f"[#{number}]({link})" if link else f"#{number}"
        parts.append(f"Upstream pull request {pr} by {_login(details.get('author'))} at "
                     f"{_head(details.get('head'))}.")
    if kind == "record_pr_mismatch" and details.get("invariant") == "dev_pr":
        parts.append("CI is awaited only on a development PR, and this contribution waited for "
                     "CI without one. Post `/upstreaming resume` to open the development PR "
                     "of the recorded head; CI is then awaited on it.")
    if kind == "resume_pause" and details.get("automatic"):
        parts.append("The controller resumed its own stop after a processing error, since the "
                     "pipeline code changed. A new error pauses the contribution again until "
                     "the next change; `/upstreaming pause` keeps it stopped.")
    if kind in ("open_development_pr", "confirm_development_pr") \
            and details.get("pr_number") is not None:
        number = _quotable(details.get("pr_number"))
        fork = ((record or {}).get("fork") or {}).get("name")
        # The development PR is in the fork, so it is linked there: a bare
        # number would link a pull request of this repository.
        parts.append(f"Development PR {comment_links.issue_link(fork, int(number), 'pull')}."
                     if fork and number.isdigit() else f"Development PR `#{number}`.")
    if failed_step(event) == lifecycle.DEVELOPMENT_PR_NOT_OPENED or (
            kind == "record_reminder"
            and details.get("pending_human_action") == lifecycle.DEVELOPMENT_PR_NOT_OPENED):
        parts.append(_development_pr_guidance(details))
    if (kind == "require_provisioning_intervention" and "attempts" in details) \
            or failed_step(event) == PROVISIONING_EXHAUSTED or (
            kind == "record_reminder"
            and details.get("pending_human_action") == PROVISIONING_EXHAUSTED):
        parts.append(_provisioning_exhausted_guidance(details))
    if (kind == "require_provisioning_intervention" and details.get("failure")
            and "attempts" not in details) or (
            kind == "record_reminder"
            and details.get("pending_human_action") == PROVISIONING_FAILED):
        parts.append(_provisioning_failure_guidance(details))
    if kind == "record_reminder" and state == "handoff.waiting_upstream_pr":
        bound = details.get("bound_to") or {}
        link = _link(details.get("package_url"))
        package = f"[submission package]({link})" if link else "submission package"
        who = f" Submitter: {_login(details['submitter'])}." if details.get("submitter") else ""
        parts.append(f"The {package} names the clean head {_head(bound.get('head'))}.{who}")
    if kind == "record_reminder" and details.get("requested_at"):
        parts.append(f"Requested at {_quotable(details['requested_at'])}.")
    if kind in SUBMISSION_REQUESTS and _submission_request(event):
        bound = details.get("bound_to") or details
        parts.append(f"Candidate head: {_head(bound.get('head'))}.")
    for key in ("mismatch", "incomplete", "why"):
        if details.get(key):
            parts.append(f"Observed: `{_quotable(details[key])}`.")
    if kind == "verify_release" and isinstance(details.get("releases"), dict):
        parts.append("Releases: " + ", ".join(_release_links(details)) + ".")
    if kind == "close_planning" and isinstance(details.get("pypi"), dict):
        parts.append("PyPI: " + "; ".join(
            _close_finding(name, entry) for name, entry in sorted(details["pypi"].items())
            if isinstance(entry, dict)) + ".")
    if kind == "return_for_feedback" \
            and isinstance(details.get("series_requirements_unmet"), list):
        # Ids only: they match a fixed pattern; the descriptions are planner
        # text and are not rendered.
        ids = [i for i in details["series_requirements_unmet"]
               if isinstance(i, str) and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", i)]
        if ids:
            parts.append(f"Unmet series requirements of the plan at {_head(details.get('head'))}: "
                         + ", ".join(f"`{i}`" for i in ids) + ".")
    if kind == "nominate_for_handoff" and details.get("series_requirements"):
        parts.append(f"Series requirements: {_quotable(details['series_requirements'])}.")
    if kind == "record_merge" and details.get("merge_sha"):
        parts.append(f"Merge commit: {_head(details['merge_sha'])}.")
    override = details.get("admission_override")
    if override:
        parts.append(f"Admission override: {_override_text(override)}.")
    if details.get("admission_override_not_applied"):
        parts.append("The recorded admission override was not applied.")
    grant = details.get("scope_grant")
    if isinstance(grant, dict):
        parts.append(f"Scope grant: {_grant_text(grant)}.")
    return "".join(" " + p for p in parts)


# The rows of an upstream that could not be read, of a base branch the
# record followed after the upstream renamed it (while the upstream PR is
# open, or before it was opened, when `verify_upstream_pr` names the rename),
# and of a wait for the upstream ending once it is read again. Their
# entries, and the reminders of their waits, are written in plain words
# (`plain_message`): they name no verb, budget, field, state, or pending
# action of the table.
UNAVAILABLE_KINDS = frozenset({"require_base_branch", READS_EXHAUSTED, REPOSITORY_EXHAUSTED})
REPOSITORY_KINDS = frozenset({REPOSITORY_EXHAUSTED})
RENAMED_BASE_KINDS = frozenset({"follow_renamed_base", "resume_renamed_base"})
READ_AGAIN_KINDS = frozenset({"resume_upstream_read"})
UNAVAILABLE_PENDING = frozenset({lifecycle.BASE_BRANCH_UNAVAILABLE, lifecycle.UPSTREAM_UNAVAILABLE})


def _branch(details: dict) -> str:
    base = details.get("base_ref")
    return f"`{_quotable(base)}`" if base else "the default branch"


def _renamed(details: dict, when: str) -> str:
    number = _quotable(details.get("pr_number"))
    new = f"`{_quotable(details.get('renamed_to'))}`"
    return (f"The upstream renamed the base branch {_branch(details)} to {new}{when}. The "
            f"upstream pull request #{number} targets {new}, so the contribution now follows "
            f"it. The base commit {_head(details.get('base_sha'))} is unchanged.")


def _unavailable_cause(kind: str, details: dict) -> str:
    """Which cause applied, in plain words: the branch does not exist, was
    renamed, or could not be read; the repository could not be read; or the
    record followed a renamed branch."""
    if kind in RENAMED_BASE_KINDS:
        return _renamed(details, "")
    failed = ""
    if isinstance(details.get("count"), int):
        since = _quotable(details.get("since") or "")
        failed = (" Reads have failed" + (f" since {since}" if since else "")
                  + f": {details['count']} counted failures")
        if isinstance(details.get("repository_failures"), int):
            failed += f", {details['repository_failures']} of them for the repository itself"
        failed += "."
    if kind in REPOSITORY_KINDS:
        repository = f"`{_quotable(details.get('repository'))}`"
        return (f"Cause: the upstream repository {repository} could not be read (it may have "
                "been deleted, made private, or the token lost access)." + failed)
    if details.get("renamed_to"):
        return (f"Cause: the upstream renamed the base branch {_branch(details)} to "
                f"`{_quotable(details['renamed_to'])}`.")
    if isinstance(details.get("count"), int):
        return f"Cause: the upstream base branch {_branch(details)} could not be read." + failed
    return f"Cause: the upstream says the base branch {_branch(details)} does not exist."


def _unavailable_guidance(record: dict, event: dict) -> str:
    """What a human can do while the upstream is unavailable. A wait that
    failed reads caused ends on its own once the upstream is read again, and
    a resume reads it again at once. A restart on
    another branch is a refresh of the parked contribution: it is named
    only after a park, and never while the upstream PR is open, which
    refuses it."""
    pending = record.get("pending_human_action") or {}
    if engine.state_key(record) not in engine.HUMAN_WAITS or record.get("paused") \
            or pending.get("kind") not in UNAVAILABLE_PENDING:
        return ""
    revision = record["revision"]
    by_reads = pending.get("counter") == "github_failures"
    if pending["kind"] == lifecycle.UPSTREAM_UNAVAILABLE:
        return (" The pipeline keeps reading it and continues on its own once it can be read "
                "again; a resume reads it again at once.")
    if by_reads:
        text = (" The pipeline keeps reading the branch and continues on its own once it can be "
                "read again; a resume reads it again at once.")
    else:
        text = " Once the branch can be read again, resume."
    if record["phase"] == "upstream_review" or record.get("upstream_pr"):
        return text + (" The upstream pull request is open, so a restart on another branch is "
                       "refused; a rename the pull request follows is applied without a "
                       "command.")
    renamed = ((event.get("details") or {}).get("renamed_to"))
    branch = renamed if isinstance(renamed, str) and re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9._/-]{0,254}", renamed) else "NAME"
    return text + (" To continue on another branch, park first; then, once it is parked, post "
                   f'`/upstreaming refresh revision={revision} branch={branch} reason="..."`.')


def _waits_for_upstream(event: dict, record: dict) -> bool:
    """Whether ``event`` is a reminder of a wait for an unavailable
    upstream."""
    details = event.get("details") or {}
    pending = record.get("pending_human_action") or {}
    return lifecycle.current_name(event["kind"]) in REMINDER_VERBS \
        and engine.state_key(record) == lifecycle.current_name(details.get("to_state")) \
        and pending.get("kind") in UNAVAILABLE_PENDING


def plain_message(event: dict, record: dict) -> str | None:
    """The entry of an event about an unavailable upstream, in plain words,
    or ``None`` for any other event: what happened and why, what was
    observed, and what a human can do. It names no verb, budget, field, or
    pending action of the table; the commands below the entry are the only
    names a human types."""
    kind = _kind(event)
    details = event.get("details") or {}
    # The error of a counted read; a definitive answer is the cause itself.
    observed = (f" Last error: `{_quotable(details['why'])}`."
                if details.get("why") and isinstance(details.get("count"), int) else "")
    if kind in UNAVAILABLE_KINDS:
        what = ("the upstream repository is unavailable" if kind in REPOSITORY_KINDS
                else "the upstream base branch is unavailable")
        return (f"The contribution waits for a human: {what}. "
                + _unavailable_cause(kind, details) + observed
                + _unavailable_guidance(record, event))
    if kind == "follow_renamed_base":
        return _renamed(details, " while the upstream pull request is open") \
            + " The contribution continues without a command."
    if kind == "resume_renamed_base":
        return (_renamed(details, " while the upstream pull request is open")
                + " The wait the rename caused ends without a command, and the revision that "
                  "was due is prepared again.")
    if kind in READ_AGAIN_KINDS:
        what = ("repository" if details.get("pending_human_action") == lifecycle.UPSTREAM_UNAVAILABLE
                else f"base branch {_branch(details)}")
        return (f"The upstream {what} can be read again, so the wait for it ends without "
                "a command, and the contribution continues with the step that was due.")
    if kind == "verify_upstream_pr" and details.get("renamed_to"):
        link = _link(details.get("url"))
        number = _quotable(details.get("pr_number"))
        pr = f"[#{number}]({link})" if link else f"#{number}"
        return (_renamed(details, " before the pull request was opened")
                + f" Pull request {pr} by {_login(details.get('author'))} at "
                  f"{_head(details.get('head'))} is recorded, and the contribution now waits "
                  "for its upstream CI and review.")
    if _waits_for_upstream(event, record):
        pending = record["pending_human_action"]
        what = ("the upstream repository is unavailable"
                if pending["kind"] == lifecycle.UPSTREAM_UNAVAILABLE
                else "the upstream base branch is unavailable")
        requested = (f" Requested at {_quotable(details['requested_at'])}."
                     if details.get("requested_at") else "")
        return (f"Reminder: the contribution still waits for a human because {what}."
                + requested + _unavailable_guidance(record, event))
    return None


def _close_finding(name, entry: dict) -> str:
    """How PyPI serves one distribution, as the reconciler confirmed a
    decision close: its latest release and one wheel, quoted."""
    release = f"`{_quotable(name)} {_quotable(entry.get('version'))}`"
    wheel = f"`{_quotable(entry.get('wheel'))}`"
    if entry.get("served_by") == "riscv64":
        return f"{release} (riscv64 wheel {wheel})"
    if entry.get("served_by") == "pure":
        return f"{release} (pure-Python wheels only)"
    return release


def _processing_error(event: dict) -> str:
    """The error a ``pause_on_processing_error`` event recorded: its class,
    its bounded message, the step, and the run. Never a traceback."""
    details = event.get("details") or {}
    error = _quotable(f"{details.get('error_class') or 'Error'}: {details.get('message') or ''}")
    step = _quotable(details.get("step") or "unknown")
    run = _quotable(details.get("run_id") or "unknown")
    return f"\n\n> {error}\n\nStep: {step}. Run: {run}.\n\n"


def _budget_note(event: dict) -> str:
    """The spent count or the exhausted counters an exhaustion recorded."""
    details = event.get("details") or {}
    if isinstance(details.get("count"), int) and details.get("limit") is not None:
        return f" Spent: {details['count']} of {_quotable(details['limit'])}."
    if details.get("exhausted"):
        spent = ", ".join(f"`{_quotable(name)}`" for name in details["exhausted"])
        return f" Exhausted: {spent}."
    return ""


def _override_text(override: dict) -> str:
    """The class and paths of an admission override, quoted for the issue.
    The controller records an override only with both."""
    return (f"class `{_quotable(override.get('class') or '')}`, paths "
            f"`{_quotable(', '.join(override.get('paths') or []))}`")


def _grant_text(grant: dict) -> str:
    """The paths and operations of a scope grant, quoted for the issue."""
    paths = [p for p in grant.get("paths") or [] if isinstance(p, str)]
    operations = [o for o in grant.get("operations") or [] if o in ("append", "rewrite")]
    return (f"paths `{_quotable(', '.join(paths)) if paths else 'none'}`, operations "
            f"`{', '.join(operations) if operations else 'none'}`")


def _quoted_comments(event: dict) -> str:
    """The comments an explanation event recorded, for the tracking issue,
    each quoted as readable Markdown (:func:`_markdown`): nothing in it
    notifies, links an issue, loads an image, or is HTML."""
    details = event.get("details") or {}
    lines = []
    for item in details.get("comments") or []:
        url = _link(item.get("url"))
        lines.append(f"\n> {_markdown(item.get('body'))}" + (f" ([comment]({url}))" if url else ""))
    return ("\n" + "".join(lines) + "\n\n") if lines else ""


def _login(value) -> str:
    """A GitHub login as a mention, or a code span when it is not one."""
    text = str(value or "")
    return f"@{text}" if re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})", text) \
        else f"`{_quotable(text)}`"


_TEMPLATES = {
    "/upstreaming pause": '/upstreaming pause revision={revision} reason="..."',
    "/upstreaming resume": '/upstreaming resume revision={revision} reason="..."',
    "/upstreaming park": '/upstreaming park revision={revision} reason="..."',
    "/upstreaming refresh": '/upstreaming refresh revision={revision} reason="..."',
    "/upstreaming abandon": '/upstreaming abandon revision={revision} reason="..."',
    "/upstreaming submit-upstream": "/upstreaming submit-upstream revision={revision} head={head}",
    "/upstreaming retract-pr": "/upstreaming retract-pr revision={revision} head={head}",
    "/upstreaming track": ('/upstreaming track revision={revision} pr=NUMBER_OR_URL '
                           'reason="..."'),
    # The resume that grants the scope of the write tasks that follow
    # (``controller.scope_grant``): offered where a worker asked a question,
    # never by the table lines, since its verb is not a command.
    "/upstreaming resume-grant": ('/upstreaming resume revision={revision} paths=FILE,FILE '
                                  'operations=rewrite reason="..."'),
    "/upstreaming resume-paths": ('/upstreaming resume revision={revision} paths=FILE,FILE '
                                  'reason="..."'),
}
# The commands whose row in a state checks the exact head, by state.
_HEAD_TEMPLATES = {
    ("handoff.waiting_upstream_pr", "/upstreaming refresh"):
        '/upstreaming refresh revision={revision} head={head} reason="..."',
}
# The head a command names in a state of the table.
_HEADS = {"handoff.awaiting_submission": lambda r: (r.get("handoff_request") or {}).get("head"),
          "handoff.waiting_upstream_pr": lambda r: r.get("clean_head_sha")}
# The refresh from `parked.idle` that records an admission override, offered
# beside the plain refresh: a plan that decides park then admits
# development with the override's class and paths.
REFRESH_OVERRIDE = ('/upstreaming refresh revision={revision} class={admission} '
                    'paths="{paths}" reason="..."')


def _table_command_lines(record: dict) -> list[str]:
    """The commands the lifecycle table offers in the record's state."""
    state = engine.state_key(record)
    paused = bool(record.get("paused"))
    offered = []
    if lifecycle.LIFECYCLE[state].kind != "terminal" or paused:
        offered = [t.command for flag in lifecycle.FLAGS.values()
                   for t in (flag.cleared_by if paused else flag.set_by).values() if t.command]
    for edge in lifecycle.state_edges(state):
        command = edge.transition.command
        if not command or command in offered:
            continue
        if paused and command not in engine.PAUSED_COMMANDS:
            continue
        offered.append(command)
    head = _HEADS.get(state, lambda r: None)(record)
    lines = [_HEAD_TEMPLATES.get((state, c), _TEMPLATES[c]).format(
                 revision=record["revision"], head=head)
             for c in offered if c in _TEMPLATES and c.split()[-1] in commands.GRAMMAR]
    if state == "parked.idle":
        lines.append(REFRESH_OVERRIDE.format(
            revision=record["revision"],
            admission=record.get("admission_class") or "configuration_integration",
            paths=",".join(record.get("scope_paths") or [".github/workflows/*"])))
    return lines


def _command_lines(record: dict) -> list[str]:
    """The commands an authorized human may post next, from the table."""
    return _table_command_lines(record)


# --------------------------------------------------------------------------
# The short entry
#
# What a human reads first: one line on what happened in plain words (no
# state, verb, or budget name), "**Your action:**" with the exact command or
# step (or "Nothing to do."), and at most two bullets of context. The
# technical text above, with the state, the verb, the revision, and the run,
# follows in one collapsed `<details>`; the table is the ledger.

class Steps(NamedTuple):
    """What a human does: a lead sentence, and the choices, each a text and
    the verb of the command to post (``None`` for a step without one)."""
    lead: str
    choices: tuple[tuple[str, str | None], ...]


def _one(text: str, verb: str) -> Steps:
    """One command to post, after ``text``."""
    return Steps("", ((text, verb),))


def _resume_or_park(lead: str) -> Steps:
    return Steps(lead, (("Then, to continue, post:", "resume"), ("Or, to stop, post:", "park")))


# What a human reads for the pending action a wait records, and what to do:
# the commands are named with the record's revision.
PENDING_ENTRIES = {
    "planning_failed": ("Planning failed too many times.",
                        _resume_or_park("Read the failed `Planner` runs and fix the cause.")),
    "task_budget_exhausted": ("The agent used up its tries.",
                              Steps("Decide whether the agent tries again.",
                                    (("To allow more tries, post:", "resume"),
                                     ("Or, to stop, post:", "park")))),
    "task_failed": ("The agent task did not run or did not finish.",
                    _one("Read the failed runs, fix the cause, then post this command:", "resume")),
    "task_failed|publication_infrastructure_failure": (
        "The agent task, or the publication of its patch, failed.",
        _one("Read the failed runs, fix the cause, then post this command:", "resume")),
    "development_pr_not_opened": ("The development PR could not be opened.",
                                  _one("Read the failed `Controller` runs, fix the cause, then post "
                                       "this command:", "resume")),
    "development_pr_launch_exhausted": ("The development PR could not be opened.",
                                        _one("Read the failed `Controller` runs, fix the cause, then "
                                             "post this command:", "resume")),
    "development_pr_mismatch": ("CI was awaited, but there is no development PR.",
                                _one("To open it, post this command:", "resume")),
    "ci_interrupted": ("CI runs were interrupted again and again.",
                       _resume_or_park("Check the runners.")),
    # The same pending action in development: a resume only reruns the jobs,
    # so a change to the series (jobs that must not run on the fork) is asked
    # for in a review of the development PR, which ends the wait by itself.
    "development.ci_interrupted": (
        "CI runs were interrupted again and again.",
        Steps("Check the runners.",
              (("Then, to rerun the jobs, post:", "resume"),
               ("Or, to have the series changed instead (for example so that these jobs do not "
                "run on the fork), request the change in a review of {pr}: the agent then "
                "answers it, with no command needed.", None),
               ("Or, to stop, post:", "park")))),
    "head_ci_missing": ("CI on the current head gave no verdict.",
                        Steps("Fix the workflow or the CI run, or have the series changed.",
                              (("Once the workflow or the CI run is fixed, post:", "resume"),
                               ("Or, to have the series changed, request the change in a review "
                                "of {pr}: the agent then answers it, with no command needed.",
                                None)))),
    "upstream_branch_blocked": ("The upstream branch holds work the pipeline did not record.",
                                _one("Check the upstream branch of the fork, then post this "
                                     "command:", "resume")),
    "upstream_branch_failed": ("Building the upstream branch failed several times.",
                               _one("Read the failed controller runs, fix the cause, then post "
                                    "this command:", "resume")),
    # A resume observes CI on the clean head again; a clean head whose tree
    # no CI ran on (a debug commit changed more than workflow files) needs
    # the plan made again, so the change moves into a real commit.
    "clean_head_ci_missing": (
        "CI did not run on the upstream branch.",
        Steps("Check the CI of the fork.",
              (("Once CI can run on the upstream branch, post:", "resume"),
               ("Or, if the upstream branch differs from the tested development head by more than "
                "workflow files (a debug commit changed another file), have the plan made again, "
                "so the change moves into a real commit, post:", "refresh")))),
    "submission_comment_failed": ("The submission package could not be posted.",
                                  _one("Read the failed controller runs, fix the cause, then post "
                                       "this command:", "resume")),
    "upstream_head_changed": ("The upstream PR changed under the pipeline.",
                              _resume_or_park("Check the PR.")),
    "pr_closed_unmerged": (
        "The upstream PR was closed without a merge.",
        Steps("Read why.",
              (("If another pull request carries the change (one of the maintainers, or a new "
                "one from `riscv64` of the fork), have it followed instead, post this with its "
                "number or URL:", "track"),
               ("Or, to stop here, post:", "park")))),
    # The same pending action for a tracked PR, which the pipeline does not
    # write: it is followed again once it is open again.
    "upstream_tracking.pr_closed_unmerged": (
        "The tracked upstream PR was closed without a merge.",
        Steps("Read why.",
              (("If another pull request carries the change (the one from `riscv64` of the fork "
                "returns to the usual review), have it tracked instead, post this with its "
                "number or URL:", "track"),
               ("Or, once the pull request is open again, post:", "resume"),
               ("Or, to stop here, post:", "park")))),
    "repair_budget_exhausted": ("The agent could not fix the upstream PR in its tries.",
                                Steps("Fix the PR by hand, or stop here.",
                                      (("To fix it, push the fix to the PR by hand: no command "
                                        "is needed.", None),
                                       ("Or, to stop, post:", "park")))),
    # The same pending action in development: no plan is made again on its
    # own, so a person says what to try next.
    "development.repair_budget_exhausted": (
        "The agent could not fix the failure in its tries.",
        Steps("Comment here on what to try next.",
              (("Then, to have it tried, post:", "resume"),
               ("Or, to have the plan made again, post:", "refresh"),
               ("Or, to stop, post:", "park")))),
    "answer_reviewer": ("A reviewer asked something the agent cannot answer.",
                        _one("Answer the reviewer on the upstream PR, then post this command:",
                             "resume")),
    "answer_question": (
        "The agent needs a decision before it can continue.",
        Steps("Answer in a comment on this issue.",
              (("Then, to continue, post:", "resume"),
               ("Or, if your answer lets the agent change files outside its scope, post this "
                "instead, with those exact files; keep `operations=rewrite` only if it may "
                "rewrite the history of the upstream PR:", "resume-grant")))),
    # The same pending action in development: a resume requests a task under
    # the same plan, so an answer that changes what the plan requires (a series
    # requirement, the scope) needs the plan made again.
    "development.answer_question": (
        "The agent needs a decision before it can continue.",
        Steps("Answer in a comment on this issue.",
              (("Then, to continue under the same plan, post:", "resume"),
               ("Or, if your answer only lets the agent change files outside its scope, post "
                "this instead, with those exact files:", "resume-paths"),
               ("Or, if your answer changes the plan (its scope, or something it requires of the "
                "series), post this instead:", "refresh")))),
    PROVISIONING_FAILED: ("Setting up the fork failed.",
                          _resume_or_park("Read the `Controller` run and fix the cause.")),
    PROVISIONING_EXHAUSTED: ("Setting up the fork kept failing.",
                             _resume_or_park("Read the `Controller` runs and fix the cause.")),
}
# The same, by the state of a wait the pending action does not name.
WAIT_ENTRIES = {
    "planning.waiting_human": "Planning stopped.",
    "queued.waiting_human": "Setting up the fork stopped.",
    "development.waiting_human": "Development stopped.",
    "handoff.waiting_human": "Preparing the upstream submission stopped.",
    "upstream_review.waiting_human": "The upstream PR needs a person.",
    "upstream_tracking.waiting_human": "The tracked upstream PR needs a person.",
    "release_wait.waiting_human": "The release check needs a person.",
}
# The events outside the table, in plain words.
RECORDED_ENTRIES = {
    "intake:accepted": "The request was accepted.",
    "intake:label_removed": "The request was cancelled because its label was removed.",
    "command:authorize-followup": "A follow-up of this merged contribution was authorized.",
    "development_pr_created": "The development PR was opened.",
    "ci_rerun_recorded": "The interrupted CI jobs were rerun.",
    "record_fields_migrated": "The record of this contribution was updated to the current format.",
    "record_state_renamed": "The state of this contribution got its current name.",
    "record_rejections_refunded": "Some rejected patches no longer count against the agent's tries.",
    "record_release_observation_resumed": "The release check of this contribution restarted.",
    "record_ci_wait_resumed": "CI on the development PR is started again by the pipeline.",
    "record_branches_migrated": ("This contribution moved to the `riscv64-dev` branch; its "
                                 "development PR is opened again."),
    "record_development_questions_released": ("The questions on the development PR are read "
                                              "again, and the agent answers them."),
    "record_series_requirements_superseded": ("The requirements of an earlier plan no longer "
                                              "apply; the current plan decides."),
    "record_names_migrated": "The record of this contribution was updated to the current names.",
    "record_fork_renamed": "The fork of this contribution was recorded under its new name.",
    "record_clarification_recovered": "The agent's question was waiting for a person.",
}
# The pause verbs, in plain words, with what to do.
PAUSE_ENTRIES = {
    "pause": ("Work is paused, as requested.",
              _one("When work should continue, post this command:", "resume")),
    "pause_on_processing_error": (
        "The pipeline hit an error and paused this contribution.",
        "Nothing to do: it resumes by itself once the pipeline code changes."),
    "pause_on_identity_change": (
        "The upstream repository no longer matches the one that was recorded, so work is paused.",
        _one("Check that it is still the requested project, then post this command:", "resume")),
}


def _command(record: dict, verb: str) -> str:
    """The command ``verb`` as a code span, with the record's revision (and
    the exact head, in the states whose rows check it)."""
    state = engine.state_key(record)
    name = f"/upstreaming {verb}"
    template = _HEAD_TEMPLATES.get((state, name)) or _TEMPLATES[name]
    head = _HEADS.get(state, lambda r: None)(record)
    return "`" + template.format(revision=record["revision"], head=head) + "`"


_QUESTION_MARK = re.compile(r"QUESTION FOR A HUMAN:\s*", re.I)
_OPTIONS_LABEL = re.compile(r"\bOptions?\s*:\s*", re.I)
_OPTIONS_START = re.compile(r"(?=\(a\)\s)")
_RECOMMENDATION_LABEL = re.compile(r"\bRecommend(?:ation|ed)?\s*:\s*", re.I)


# An option marker: ``1.`` as the worker writes them, or ``(a)`` as the
# questions recorded before it did.
_OPTION_NUMBER = re.compile(r"(?:^|(?<=\s))([1-8])\.\s")
_OPTION_LETTER = re.compile(r"(?:^|(?<=\s))\(([a-h])\)\s")
# A CI run the worker names by its number alone ("run 49834425620", "run
# #49834425620"), outside a link or a URL.
_BARE_RUN = re.compile(r"(?<![\w\[/.-])(run) #?([1-9][0-9]{5,19})(?![\w/])", re.I)


def _options(text: str) -> tuple[list[str], bool]:
    """The options ``text`` lists as ``1. ... 2. ...`` (or, in a question
    recorded before, ``(a) ... (b) ...``), each its own item without its
    marker, or the whole text as one item; and whether letters marked them.
    Only markers in order split it, so a stray ``(e)`` or ``5.`` inside an
    option stays in it."""
    for marker, first, lettered in ((_OPTION_NUMBER, "1", False), (_OPTION_LETTER, "a", True)):
        starts, expected = [], first
        for match in marker.finditer(text):
            if match.group(1) == expected:
                starts.append(match)
                expected = chr(ord(expected) + 1)
        if len(starts) >= 2:
            ends = [m.start() for m in starts[1:]] + [len(text)]
            return [text[m.end():end] for m, end in zip(starts, ends)], lettered
    return [text], False


def _link_runs(text: str, record: dict) -> str:
    """``text`` with each CI run named by its number alone, outside a code
    span, written as the URL of that run on the fork, which :func:`_markdown`
    shows as a link: the worker's CI runs on the fork."""
    fork = (record.get("fork") or {}).get("name")
    if not (isinstance(fork, str) and _REPOSITORY.fullmatch(fork)):
        return text
    out, at = [], 0
    for m in list(_CODE_SPAN.finditer(text)) + [None]:
        plain = text[at:m.start() if m else len(text)]
        out.append(_BARE_RUN.sub(
            lambda r: f"https://github.com/{fork}/actions/runs/{r.group(2)}", plain))
        if m:
            out.append(m.group(0))
            at = m.end()
    return "".join(out)


class _Paragraphs(str):
    """Context of an entry shown as its own paragraphs, not as a bullet."""


def _question_blocks(details: dict, record: dict) -> list[str]:
    """The question a worker asked a human as paragraphs: the question, the
    options it offers as a numbered list when it lists them, and the
    recommendation. Paragraphs, not bullets, so that a quote reply on GitHub
    keeps them whole. The text is recorded worker output, shown as readable
    Markdown (:func:`_markdown`): nothing in it notifies, links an issue,
    loads an image, or is HTML. A CI run named by its number is linked to
    its page on the fork (:func:`_link_runs`)."""
    text = _link_runs(str(details.get("question") or ""), record)
    marked = _QUESTION_MARK.search(text)
    if marked:
        text = text[marked.end():]
    # An "Options:" label starts the options; an "(a)" starts them only in
    # a question with no label, so "option (a)" in the question stays in it.
    cut = _OPTIONS_LABEL.search(text) or _OPTIONS_START.search(text)
    question, options = (text[:cut.start()], text[cut.end():]) if cut else (text, "")
    # A "Recommendation:" label after the options ends them.
    told = _RECOMMENDATION_LABEL.search(options) if cut else _RECOMMENDATION_LABEL.search(question)
    recommendation = ""
    if told and cut:
        options, recommendation = options[:told.start()], options[told.end():]
    elif told:
        question, recommendation = question[:told.start()], question[told.end():]
    listed, lettered = _options(" ".join(options.split()))
    listed = [o for o in listed if _bound(o)]
    if lettered and len(listed) > 1:
        # The list is numbered, so "option (b)" of the recommendation of a
        # lettered question reads "option 2". The question is left as
        # written: it may name an option of an earlier question.
        recommendation = re.sub(r"\(([a-h])\)", lambda m: str(ord(m.group(1)) - 96)
                                if ord(m.group(1)) - 96 <= len(listed) else m.group(0),
                                recommendation)
    blocks = []
    if _bound(question):
        blocks.append("**Question:**\n" + "\n".join(
            ("> " + line) if line else ">" for line in _markdown_lines(question)))
    items = [_markdown(o) for o in listed]
    if items:
        blocks.append("**Options:**\n\n" + "\n".join(f"{n}. {i}" for n, i in enumerate(items, 1)))
    if _bound(recommendation):
        blocks.append("**Recommendation:** " + _markdown(recommendation))
    return [_Paragraphs("\n\n".join(blocks))] if blocks else []


def _development_pr(record: dict) -> str:
    """The development PR as a Markdown link, or its name when not known."""
    fork = record.get("fork") or {}
    name, number = fork.get("name"), fork.get("pr_number")
    if isinstance(name, str) and _REPOSITORY.fullmatch(name) and isinstance(number, int):
        return comment_links.link(f"https://github.com/{name}/pull/{number}", "the development PR")
    return "the development PR"


def _development_pr_bullet(record: dict) -> list[str]:
    """A bullet linking the development PR, so the change is one click away
    from the request to submit it, or nothing when it is not known."""
    fork = record.get("fork") or {}
    name, number = fork.get("name"), fork.get("pr_number")
    if isinstance(name, str) and _REPOSITORY.fullmatch(name) and isinstance(number, int):
        return [f"Development PR: {comment_links.issue_link(name, number, 'pull')}"]
    return []


def _block(command: str, indent: str = "") -> str:
    """``command`` as a code block, which GitHub shows with a copy button."""
    return "\n".join(indent + line for line in ("```text", command, "```"))


def _fill(action: str | Steps, record: dict) -> str:
    """The Markdown of an action, with the development PR linked and each
    command, named with the record's revision, in its own code block: one
    command follows its sentence; several are a list of choices, each one
    the text that says when to post it and the block under it."""
    if isinstance(action, str):
        return action.format(pr=_development_pr(record))
    pr = _development_pr(record)
    choices = [(text.format(pr=pr), verb and _command(record, verb).strip("`"))
               for text, verb in action.choices]
    if len(choices) == 1 and choices[0][1]:
        text, command = choices[0]
        return " ".join(filter(None, (action.lead, text))) + "\n\n" + _block(command)
    # The list uses `*`, so that the context bullets (`-`) after it are a list
    # of their own.
    items = [f"* {text}" + (f"\n\n{_block(command, '  ')}" if command else "")
             for text, command in choices]
    return action.lead + "\n\n" + "\n\n".join(items)


def _reminder(what: str) -> str:
    """``what`` as the rest of a reminder line."""
    word = what.split(" ", 1)[0]
    return "Reminder: " + (what if word.isupper() or word[1:2].isupper() else what[0].lower() + what[1:])


def _repo_link(name: str) -> str:
    return f"[`{name}`](https://github.com/{name})"


def _silent_ci_bullets(details: dict) -> list[str]:
    """The two bullets of a CI that never started (`require_head_ci` with
    `silent_hours`): the workflows of the fork with their state and why the
    pipeline disables one, and the trigger filters that skip the base of the
    development PR."""
    workflows = [w for w in (details.get("workflows") or []) if isinstance(w, dict)]
    base = _quotable(details.get("base_ref"))
    if not workflows:
        return ["The workflows of the fork could not be read."]
    names = []
    for w in workflows:
        name = f"`{_quotable(w.get('path', '').rsplit('/', 1)[-1])}`"
        if w.get("disabled_because"):
            names.append(f"{name} disabled: {_quotable(w['disabled_because'])}")
        else:
            names.append(f"{name} {_quotable(w.get('state'))}")
    skipped = [f"`{_quotable(w.get('path', '').rsplit('/', 1)[-1])}`: "
               f"{_quotable(w['trigger'])}" for w in workflows if w.get("trigger")]
    return ["Workflows: " + "; ".join(names) + ".",
            (f"Filters that skip the base `{base}`: " + "; ".join(skipped) + "." if skipped
             else f"No trigger filter skips the base `{base}`.")]


def _fork_clash_entry(details: dict, upstream) -> tuple[str, str, list[str]] | None:
    """The short entry of a fork that clashes with the approved upstream:
    what it is, what to do, and at most two bullets. Only the validated
    names of the clash are shown, as links; ``None`` when the details carry
    none."""
    clash = provisioning.clean_clash(details.get("clash"))
    if not clash or details.get("failure") != "fork_mismatch":
        return None
    fork, parent, source, used = (clash.get(k) for k in ("fork", "parent", "source", "used_by"))
    up = _repo_link(upstream) if isinstance(upstream, str) \
        and provisioning.repository_name(upstream) else "the upstream"
    of = _repo_link(parent) if parent else "another repository"
    owner = _resume_or_park("Have an organization owner remove or rename the fork once nothing "
                            "needs it.")
    held = [f"Contribution `{used}` uses it."] if used else []
    case = clash["case"]
    if case == "same_network":
        what = (f"The fork `{fork}` already belongs to another contribution." if used
                else f"The fork `{fork}` already exists for another repository of the same fork network.")
        return what, owner if not used else Steps(
            "Decide which contribution keeps the fork.",
            (("If the other one is done with it, have an organization owner remove or rename the "
              "fork, then post:", "resume"),
             ("Or, to stop this one, post:", "park"))), [f"It is a fork of {of}, in the same fork network as {up}; GitHub "
                              "allows only one fork per network in the organization."] + held
    if case == "not_a_fork":
        return (f"The repository `{fork}` already exists and is not a fork.", owner,
                [f"The pipeline needs a fork of {up} there, and never replaces a repository it did "
                 "not create."])
    if case == "other_network":
        net = f" (network root {_repo_link(source)})" if source and source != parent else ""
        return (f"The fork `{fork}` belongs to an unrelated fork network.", owner,
                [f"It is a fork of {of}{net}, not of {up}."] + held)
    if case == "archived":
        return (f"The fork `{fork}` is archived.",
                _resume_or_park("Have an organization owner unarchive it."),
                ["The pipeline cannot write to an archived fork, and never unarchives it."])
    if case == "id_changed":
        return (f"The fork `{fork}` is not the repository the pipeline recorded.",
                _resume_or_park("Check who created it again."),
                ["Its repository ID changed: it was deleted and created again outside the pipeline."])
    return None


def _first_sentence(text: str) -> str:
    """The first sentence of a text the pipeline wrote, whole; the whole text
    is in the technical part of the entry."""
    return re.split(r"(?<=[.!?])\s+", " ".join(str(text).split()), maxsplit=1)[0]


def _plain_unavailable(event: dict, record: dict, kind: str, details: dict):
    """The short entry of an event about an unavailable upstream, or
    ``None``."""
    pending = record.get("pending_human_action") or {}
    waiting = engine.state_key(record) in engine.HUMAN_WAITS and not record.get("paused") \
        and pending.get("kind") in UNAVAILABLE_PENDING
    if kind in RENAMED_BASE_KINDS or kind in READ_AGAIN_KINDS:
        what = ("The upstream renamed its base branch, and the contribution follows it."
                if kind in RENAMED_BASE_KINDS else "The upstream can be read again.")
        return what, "Nothing to do.", []
    if kind == "verify_upstream_pr" and details.get("renamed_to"):
        return ("The upstream PR is open, and its base branch was renamed first.",
                "Nothing to do.", [_first_sentence(_renamed(details, ""))])
    if not (kind in UNAVAILABLE_KINDS or _waits_for_upstream(event, record)):
        return None
    repository = kind in REPOSITORY_KINDS or pending.get("kind") == lifecycle.UPSTREAM_UNAVAILABLE
    what = ("The upstream repository cannot be read." if repository
            else "The upstream base branch cannot be read.")
    if kind not in UNAVAILABLE_KINDS:
        what = _reminder(what)
    if (waiting and pending.get("counter") == "github_failures") \
            or kind in (READS_EXHAUSTED, REPOSITORY_EXHAUSTED):
        action = _one("Nothing to do: the pipeline keeps reading it. To read it now, post this "
                      "command:", "resume")
    else:
        action = _one("Once it can be read again, post this command:", "resume")
    cause = _first_sentence(_unavailable_cause(
        kind if kind in UNAVAILABLE_KINDS
        else REPOSITORY_EXHAUSTED if repository else "require_base_branch", details))
    return what, _fill(action, record), [cause]


BUDGET_WORDS = {
    "task_total": "all task tries", "failed_tasks": "tries in a row that did not succeed",
    "test_reruns": "CI reruns on this head", "github_failures": "tries of GitHub calls and reads",
}


def _bound(text) -> str:
    """Recorded text as one redacted line, whole: no text is cut, and what
    the pipeline records is bounded where it is stored. It is shown in a
    code span only."""
    body = isolation.clean_text(text or "", WHOLE).replace("<!--", "").replace("-->", "")
    body = " ".join(body.replace("`", "'").split())
    return re.sub(r"https?://[^\s`)\]]+", "link", body)


def _span(text) -> str:
    return f"`{_bound(text)}`"


# A code span of recorded Markdown: kept as it is.
_CODE_SPAN = re.compile(r"(`+)(.+?)\1")
# What renders or notifies outside a code span: a mention, an issue or pull
# request reference, an image, and raw HTML.
_LIVE = re.compile(r"(?<![\w`])(@[\w-]+|[\w.-]+/[\w.-]+#\d+|#\d+)|!\[|[<>]")


# A Markdown link, and a bare URL.
_MD_LINK = re.compile(r"\[([^\]\n]*)\]\(([^()\s]*)\)")
_URL = re.compile(r"https?://[^\s`)\]]+")
_LINKS = re.compile(f"{_MD_LINK.pattern}|{_URL.pattern}")


def _defuse(text: str) -> str:
    def one(m: re.Match) -> str:
        if m.group(1):
            return f"`{m.group(1)}`"
        return {"![": "!\\[", "<": "&lt;", ">": "&gt;"}[m.group(0)]

    def links(m: re.Match) -> str:
        if m.group(1) is not None:
            return m.group(0) if _link(m.group(2)) else m.group(1)
        url = m.group(0).rstrip(".,;:!?'\"")
        return (comment_links.link(url) + m.group(0)[len(url):]) if _link(url) else "link"
    return _LINKS.sub(links, _LIVE.sub(one, text))


def _markdown(text) -> str:
    """Recorded text as readable inline Markdown, whole and on one line:
    redacted, its code spans, emphasis and links rendered as written, while
    nothing in it notifies, links an issue, loads an image, or is HTML.
    Mentions and issue references are held in code spans, an image is shown
    as its link, and ``<`` and ``>`` are escaped. Only a link to GitHub is
    kept, a bare one as a Markdown link with a short text
    (``comment_links``): any other URL becomes the word "link", and a
    Markdown link to another site keeps its text only."""
    body = isolation.clean_text(text or "", WHOLE).replace("<!--", "").replace("-->", "")
    body = " ".join(body.split())
    out, at = [], 0
    for m in _CODE_SPAN.finditer(body):
        out.append(_defuse(body[at:m.start()]))
        out.append(m.group(0))
        at = m.end()
    out.append(_defuse(body[at:]))
    return "".join(out)


_FENCE = re.compile(r"(```+|~~~+)")
# The indentation kept on a line: enough for a list nested a few levels.
MAX_INDENT = 12


def _markdown_lines(text) -> list[str]:
    """Recorded text as readable block Markdown, one line per line of it:
    its paragraphs, lists, emphasis, code spans and fenced code blocks
    render as written, with blank lines between paragraphs (one where
    several follow each other, none at the start or the end). Each line
    outside a code block is :func:`_markdown`, behind the indentation it
    had; in a fenced code block, where nothing renders or notifies, a line
    is redacted and a URL outside GitHub is the word "link", its
    indentation kept."""
    lines, fence = [], None
    for raw in str(text or "").expandtabs(4).splitlines():
        indent = " " * min(len(raw) - len(raw.lstrip(" ")), MAX_INDENT)
        if fence:
            body = isolation.clean_text(raw.strip(), WHOLE).replace("<!--", "").replace("-->", "")
            body = _URL.sub(lambda m: m.group(0) if _link(m.group(0)) else "link", body)
            if body.startswith(fence) and not body.strip(fence[0]):
                fence = None
            lines.append(indent + body if body else "")
            continue
        opened = _FENCE.match(raw.strip())
        if opened:
            fence = opened.group(1)
            info = re.sub(r"[^\w+.-]", "", raw.strip()[len(fence):])
            lines.append(indent + fence + info)
            continue
        body = _markdown(raw)
        if body or (lines and lines[-1]):
            lines.append(indent + body if body else "")
    while lines and not lines[-1]:
        lines.pop()
    return lines


def _facts(details: dict, record: dict) -> list[str]:
    """The critical facts the pipeline recorded about a stop, each one plain
    sentence: why, and which budget was spent. Recorded text is quoted."""
    found = []
    reason = next((str(details[k]) for k in ("reason", "why", "mismatch", "incomplete")
                   if details.get(k)), "")
    if details.get("problems") and isinstance(details["problems"], list):
        found.append(_sentence("Problem: " + _markdown("; ".join(str(p) for p in details["problems"]))))
    if reason:
        job = re.search(r"job '([^']{1,100})'", reason)
        cause = re.search(r"Cause:\s*(.+?)(?:\.\s|\.?$)", reason, re.S)
        said = (cause.group(1) if cause else re.sub(r"^No change:\s*", "", reason)).strip().rstrip(".")
        if job:
            found.append(f"CI fails in {_span(job.group(1))}"
                         + (_sentence(f": {_markdown(said)}") if cause else "."))
        else:
            found.append(_sentence("Why: " + _markdown(said)))
    exhausted = details.get("exhausted")
    if isinstance(exhausted, list) and exhausted:
        # An event written before the counters were merged names an earlier one.
        names = list(dict.fromkeys(
            BUDGET_WORDS.get(lifecycle.current_counter(n), "tries")
            for n in exhausted if isinstance(n, str)))
        found.append("Used up: " + ", ".join(names) + ".")
    elif isinstance(details.get("count"), int) and isinstance(details.get("limit"), int) \
            and not reason:
        found.append(f"Tried {details['count']} of {details['limit']} times.")
    else:
        counter = (record.get("pending_human_action") or {}).get("counter")
        if counter in BUDGET_WORDS and not reason and engine.state_key(record) in engine.HUMAN_WAITS:
            found.append(f"Used up: {BUDGET_WORDS[counter]}.")
    return found


def _entry(event: dict, record: dict) -> tuple[str, str, list[str], str | None]:
    """What happened, what to do, the context, and the command to post (a
    code block), for one event."""
    details = event.get("details") or {}
    kind = _kind(event)
    source = lifecycle.current_name(details.get("from_state"))
    target = lifecycle.current_name(details.get("to_state")) or engine.state_key(record)
    plain = _plain_unavailable(event, record, kind, details)
    if plain:
        return (*plain, None)
    if kind in PAUSE_ENTRIES:
        what, action = PAUSE_ENTRIES[kind]
        bullets = []
        if kind == "pause_on_processing_error":
            bullets.append("Error: " + _span(f"{details.get('error_class') or 'Error'}: "
                                              f"{details.get('message') or ''}") + ".")
        return what, _fill(action, record), bullets, None
    request = _submission_request(event)
    reminder = kind in REMINDER_VERBS
    if kind == "record_explanation":
        return ("A comment on the pull request was recorded as a question.",
                "Nothing to do. Answer it on the pull request if you want to.", [], None)
    if request:
        bound = details.get("bound_to") or details
        what = "CI passed, so this contribution can go upstream."
        return (_reminder(what) if reminder else what, "To submit it upstream, post this command:",
                _development_pr_bullet(record) + [f"Candidate head: `{bound['head'][:12]}`"],
                request)
    if target == "handoff.waiting_upstream_pr":
        link = _link(details.get("package_url"))
        package = f"[submission package]({link})" if link else "submission package on this issue"
        bullets = []
        if details.get("submitter"):
            bullets.append(f"Submitter: {_login(details['submitter'])}")
        return (_reminder("The submission package is ready.") if reminder
                else "The submission package is ready.",
                f"Open the upstream pull request from the {package}. The pipeline notices it by itself.",
                bullets, None)
    transition = None
    if source in lifecycle.LIFECYCLE and target in lifecycle.LIFECYCLE and not reminder:
        transition = _transition(lifecycle.current_verb(details.get("verb") or event["kind"], source), source)
    pending = details.get("pending_human_action") if reminder else (
        _pending(kind, transition, target, record) if transition else None)
    if isinstance(pending, dict):
        pending = pending.get("kind")
    if not pending and engine.state_key(record) == target and target in engine.HUMAN_WAITS:
        pending = (record.get("pending_human_action") or {}).get("kind")
    if target == "handoff.awaiting_submission":
        head = (record.get("handoff_request") or {}).get("head") or (record.get("fork") or {}).get("head_sha")
        valid = isinstance(head, str) and re.fullmatch(r"[0-9a-f]{40}", head)
        what = "CI passed, so this contribution can go upstream."
        return (_reminder(what) if reminder else what,
                "To submit it upstream, post this command:" if valid
                else _fill(_one("To submit it upstream, post this command:", "submit-upstream"),
                           record),
                _development_pr_bullet(record),
                submit_command(record["revision"], head) if valid else None)
    if target in engine.HUMAN_WAITS:
        what, action = PENDING_ENTRIES.get(
            f"{target.split('.')[0]}.{pending}", PENDING_ENTRIES.get(pending or "", (
                WAIT_ENTRIES.get(target, "This contribution needs a person."),
                _resume_or_park("Fix the cause."))))
        bullets = []
        asked = pending == "answer_question"
        if asked and not reminder:
            bullets += _question_blocks(details, record)
        if pending == "answer_reviewer" and not reminder:
            if details.get("result_status") == "no_change" and details.get("reason"):
                ci = re.search(r"\bCI\b|job '", str(details["reason"]))
                what = ("CI fails on the upstream PR, and the agent made no change." if ci
                        else "The agent made no change to the upstream PR.")
                action = _one("Check the failure, then post this command:" if ci
                              else "Read why, answer on the PR if needed, then post this command:",
                              "resume")
            else:
                what = "A reviewer asked something the agent cannot answer."
        elif pending in ("task_failed", "task_failed|publication_infrastructure_failure"):
            if details.get("result") == "unstarted":
                what = "The run of the task did not start."
        elif kind == "require_release_intervention":
            what = "The release of this contribution cannot be checked."
        elif pending == "head_ci_missing" and details.get("silent_hours") and not reminder:
            what = (f"No CI ran on the development PR in "
                    f"{_quotable(details['silent_hours'])} hours.")
            action = _resume_or_park("Enable or fix the workflow on the fork.")
            bullets += _silent_ci_bullets(details)
        clash = _fork_clash_entry(details, (record.get("upstream") or {}).get("full_name")) \
            if pending == PROVISIONING_FAILED else None
        if clash:
            what, action, bullets = clash[0], clash[1], list(clash[2])
        elif (kind == "require_provisioning_intervention"
              or failed_step(event) == PROVISIONING_EXHAUSTED) and details.get("failure"):
            failure = details["failure"] if isinstance(details["failure"], str) else ""
            bullets.append(
                PROVISIONING_TEMPORARY_GUIDANCE.get(failure, PROVISIONING_TEMPORARY_GUIDANCE["error"])
                if pending == PROVISIONING_EXHAUSTED
                else PROVISIONING_FAILURE_GUIDANCE.get(failure,
                                                       PROVISIONING_FAILURE_GUIDANCE["other"]))
        if not details.get("failure") and not asked:
            # A provisioning pass's own text is never shown: its code is.
            bullets += _facts(details, record)
        return (_reminder(what) if reminder else what, _fill(action, record), bullets[:2], None)
    if target == "parked.idle":
        what = {"park_planning": "Planning decided not to port this project for now.",
                "exhaust_failed_tasks": "The agent made no progress after repeated tries, so work stopped."
                }.get(kind, "Work on this contribution stopped.")
        bullets = _facts(details, record)
        if record.get("parked_reason"):
            bullets.append(_sentence("Reason: " + _markdown(record["parked_reason"])))
        return (what, _fill(_one("Nothing to do. To start again, post this command:", "refresh"),
                            record), bullets[:2], None)
    if target in ("closed.idle", "released.idle"):
        released = ", ".join(_release_links(details)) if kind == "verify_release" else ""
        what = {"verify_release": "The riscv64 release is out" + (f": {released}." if released else "."),
                "close_planning": "Planning found that nothing is left to port, so this was closed.",
                "withdraw_request": "The request was withdrawn.",
                "abandon": "This contribution was abandoned as requested."
                }.get(kind, "This contribution is finished.")
        return what, "Nothing to do.", [], None
    if kind == "record_merge":
        return ("The upstream PR was merged.", "Nothing to do.",
                ["The pipeline now waits for the release."], None)
    if kind in ("track_upstream_pr", "track_fork_pr"):
        url = _link(details.get("url"))
        number = details.get("pr_number")
        name = f"[upstream PR {number}]({url})" if url and isinstance(number, int) \
            else "the upstream PR named in the command"
        if kind == "track_fork_pr":
            return (f"This contribution now follows {name}, opened from its own `riscv64` "
                    "branch.", "Nothing to do.",
                    ["The pipeline works on this pull request as on the one it replaces: it "
                     "reads its CI and its reviews, and answers them on `riscv64`."], None)
        return (f"This contribution now tracks {name}, which is not from its own `riscv64` "
                "branch.", "Nothing to do.",
                ["The pipeline only watches this pull request and never writes to it; once it "
                 "is merged, the pipeline waits for the release."], None)
    if kind in RECORDED_ENTRIES:
        return RECORDED_ENTRIES[kind], "Nothing to do.", [], None
    if target in lifecycle.LIFECYCLE and lifecycle.LIFECYCLE[target].kind in HUMAN_KINDS:
        return ("This contribution needs a person.",
                _fill(_resume_or_park("Fix the cause."), record), [], None)
    return "The contribution moved on.", "Nothing to do.", [], None


# --------------------------------------------------------------------------
# The CI an entry is about
#
# An entry about CI names its jobs, each followed by a numbered reference
# (`[1]`), and the comment ends with the reference definitions
# (`[1]: https://github.com/<repo>/actions/runs/<run>/job/<job>?pr=<n>`).

CI_EVIDENCE_ID = re.compile(r"ci-[0-9]+-[0-9]+-[0-9]+")
CI_ID_FIELDS = ("evidence_id", "ci_evidence_id", "last_ci_evidence_id", "clean_head_ci_evidence_id")
FAILED_CONCLUSIONS = frozenset({"failure", "cancelled", "timed_out", "startup_failure"})
_REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


def ci_evidence_ids(event: dict) -> list[str]:
    """The ids of the CI evidence ``event`` names, in its details or as its
    cause."""
    details = event.get("details") or {}
    ids = [details.get(k) for k in CI_ID_FIELDS] + [(event.get("cause") or {}).get("id")]
    return list(dict.fromkeys(i for i in ids if isinstance(i, str) and CI_EVIDENCE_ID.fullmatch(i)))


def ci_source(event: dict, own: list[dict]) -> dict:
    """The event whose CI an entry for ``event`` is about: ``event`` itself,
    or for a reminder, the event that requested the pending step (its time is
    the reminder's ``requested_at``)."""
    if ci_evidence_ids(event) or event.get("kind") not in REMINDER_VERBS:
        return event
    requested = (event.get("details") or {}).get("requested_at")
    return next((e for e in own if requested and e.get("at") == requested), event)


def _pr_number(record: dict, repository_id) -> int | None:
    fork, upstream = record.get("fork") or {}, record.get("upstream") or {}
    if repository_id is not None and repository_id == fork.get("repository_id"):
        return fork.get("pr_number")
    if repository_id is not None and repository_id == upstream.get("repository_id"):
        return (record.get("upstream_pr") or {}).get("number")
    return None


def _ci_bullet(source: dict, runs: list[dict], record: dict) -> tuple[str | None, list[str]]:
    """The bullet that names the CI of an entry, and the URLs of its
    references in order. The jobs shown are those the event names as
    interrupted, or else those that failed; a run with neither is shown as
    the run of its workflow. Nothing is shown without CI evidence."""
    interrupted = set((source.get("details") or {}).get("interrupted_jobs") or [])
    urls: list[str] = []
    parts: list[str] = []
    named_jobs = False
    for ev in runs:
        ci = ev.get("ci") or {}
        repository, run = ci.get("repository"), ci.get("run_id")
        if not (isinstance(repository, str) and _REPOSITORY.fullmatch(repository)
                and isinstance(run, int)):
            continue
        pr = _pr_number(record, ci.get("repository_id"))
        query = f"?pr={pr}" if isinstance(pr, int) else ""
        base = f"https://github.com/{repository}/actions/runs/{run}"
        jobs = [j for j in ci.get("jobs") or [] if isinstance(j.get("job_id"), int)
                and (j.get("name") in interrupted if interrupted
                     else j.get("conclusion") in FAILED_CONCLUSIONS)]
        named_jobs = named_jobs or bool(jobs)
        for job in jobs:
            urls.append(f"{base}/job/{job['job_id']}{query}")
            parts.append(f"{_span(job.get('name'))} [{len(urls)}]")
        if not jobs:
            urls.append(base + query)
            workflow = str(ci.get("workflow_path") or "CI").rsplit("/", 1)[-1]
            parts.append(f"the {_span(workflow)} run [{len(urls)}]")
    if not parts:
        return None, []
    label = ("CI" if not named_jobs else "Interrupted jobs" if interrupted else "Failing jobs")
    return f"{label}: {', '.join(parts)}.", urls


def render(event: dict, record: dict, run_url: str, ci: tuple[dict, list[dict]] | None = None,
           evidence: frozenset[str] | set[str] = frozenset()) -> str:
    """The tracking issue entry for ``event``. ``ci`` is the event the entry's
    CI is about (``ci_source``) and the CI evidence it names; the entry then
    names the jobs with numbered references defined at its end. Each
    identifier of a record in ``evidence`` that the entry names is linked to
    that record in the ledger (``comment_links.link_evidence``)."""
    schemas.validate("event", event); schemas.validate("contribution", record)
    revision = event.get("to", {}).get("revision", record["revision"])
    phase = event.get("to", {}).get("phase", record["phase"])
    activity = event.get("to", {}).get("activity", record["activity"])
    if record.get("paused"):
        activity = "paused"
    kind = event["kind"]
    plain = plain_message(event, record)
    if plain is not None:
        message = plain
    else:
        message = (table_message(event, record) or RECORDED_KINDS.get(kind)
                   or f"Recorded `{_quotable(kind)}`.")
        if kind == "record_explanation":
            message += _quoted_comments(event)
        message += _observed(event, record)
        if kind == "pause_on_processing_error":
            message += _processing_error(event)
        message += _budget_note(event)
        message += _unavailable_guidance(record, event)
    what, action, bullets, command = _entry(event, record)
    visible = [what, "", f"**Your action:** {action}"]
    if command:
        visible += ["", f"```text\n{command}\n```"]
    ci_line, ci_urls = _ci_bullet(ci[0], ci[1], record) if ci else (None, [])
    paragraphs = [b for b in bullets[:2] if isinstance(b, _Paragraphs)]
    shown = ([f"- {b}" for b in bullets[:2] if not isinstance(b, _Paragraphs)]
             + ([f"- {ci_line}"] if ci_line else []))
    for block in paragraphs:
        visible += ["", block]
    if shown:
        visible += [""] + shown
    lines = _command_lines(record)
    commands_block = ""
    if lines:
        commands_block = "\n\nPossible next commands:\n\n" + "\n\n".join(_block(line) for line in lines)
    technical = (f"**Upstreaming r{revision} · {phase}/{activity}** -- {message} "
                 f"[Workflow run]({run_url})")
    marker = f"<!-- upstreaming-ledger:{record['contribution_id']}:{event['sequence']} -->"
    references = "".join(f"[{n}]: {url}\n" for n, url in enumerate(ci_urls, 1))
    # A reference held in a code span is linked to its page: clickable, and
    # it still notifies and cross-references nothing.
    upstream = (record.get("upstream") or {}).get("full_name")
    body = comment_links.link_references("\n".join(visible) + "\n\n<details>\n<summary>Details</summary>\n\n" + technical
            + commands_block + "\n\n</details>\n\n" + (references + "\n" if references else "")
            + marker, upstream)
    return comment_links.link_evidence(body, evidence)


# --------------------------------------------------------------------------
# Which events reach the tracking issue
#
# The tracking issue receives an entry only when a human is needed: when an
# event leaves the contribution waiting on a human, and when it ends the
# contribution. Everything else is shown in the event log of the status page
# only. The lifecycle table decides it:
#
# - a destination state of a kind that waits for a human step
#   (`lifecycle.REMINDER_KINDS`: `gate`, `human_wait`, `locked`), entered by
#   the event or kept at a new revision (the commands a human posts name the
#   revision, as after the first `resume` of a paused human wait);
# - the stop flag set by the event (`paused` in the event's `to`), whichever
#   verb of `lifecycle.FLAGS` set it, `pause_on_processing_error` included;
# - a destination state of kind `generation_end` (park) or `terminal`
#   (closed, abandoned, released), entered by the event;
# - a reminder of a pending human step: a rule that applies in exactly the
#   states of those kinds and keeps the state (`record_reminder`).
#
# - a status entry for a change the pipeline made without a human that the
#   human must know about (`NOTICE_VERBS`): the record followed a base
#   branch the upstream renamed (while the upstream PR is open, or before
#   it was opened, when `verify_upstream_pr` names the rename), or a wait
#   that failed reads caused ended once the upstream was read again;
# - a wait for an unavailable upstream (`UNAVAILABLE_KINDS`), also when it
#   replaces another wait of the same state;
# - the upstream PR a command had tracked (`track_upstream_pr`,
#   `track_fork_pr`): the entry names the PR the contribution follows from
#   then on, and whether the pipeline works on it.
#
# An event whose own comment on the tracking issue already tells the human
# what to do (`OWN_COMMENT_VERBS`) gets no entry: `confirm_submission_package`
# records the package comment, which names the step and the commands. The
# reminders of the wait it enters are posted as for every human wait.
#
# Replies to commands are posted by `command_feedback` and `command_reactions`.

HUMAN_KINDS = frozenset(lifecycle.REMINDER_KINDS)
END_KINDS = frozenset({"generation_end", "terminal"})
NOTICE_VERBS = RENAMED_BASE_KINDS | READ_AGAIN_KINDS | {"track_upstream_pr", "track_fork_pr"}
OWN_COMMENT_VERBS = frozenset({"confirm_submission_package"})
REMINDER_VERBS = frozenset(
    verb for verb, rule in lifecycle.RULES.items()
    if rule.target == lifecycle.SELF and frozenset(rule.kinds) == HUMAN_KINDS)


def state_kind(state: str | None) -> str | None:
    """The table kind of ``state``. A state the table does not have (a legacy
    activity) takes the kind of its phase when every state of that phase has
    the same kind, as `parked`, `closed`, and `released` do."""
    if not state:
        return None
    if state in lifecycle.LIFECYCLE:
        return lifecycle.LIFECYCLE[state].kind
    phase = lifecycle.state_phase(state)
    kinds = {s.kind for key, s in lifecycle.LIFECYCLE.items() if lifecycle.state_phase(key) == phase}
    return kinds.pop() if len(kinds) == 1 else None


def event_states(events: list[dict]) -> list[tuple[str | None, str | None]]:
    """The source and destination state of each event of one contribution,
    in sequence order. An event of the table names both in its `details`; an
    older event records only the fields it changed (`from`, `to`), which are
    folded over the events before it."""
    phase, activity = None, "idle"
    states = []
    for event in sorted(events, key=lambda e: e["sequence"]):
        details = event.get("details") or {}
        # An event written before the plan rename names the historic phase
        # and states.
        before, to = ({k: lifecycle.current_name(v) if k == "phase" else v
                       for k, v in (event.get(side) or {}).items()} for side in ("from", "to"))
        source = details.get("from_state")
        if not source and (before.get("phase") or phase):
            source = f"{before.get('phase') or phase}.{before.get('activity') or activity}"
        target = details.get("to_state")
        if not target:
            new_phase, new_activity = to.get("phase") or phase, to.get("activity") or activity
            target = f"{new_phase}.{new_activity}" if new_phase else None
        source, target = lifecycle.current_name(source), lifecycle.current_name(target)
        if target:
            phase, activity = target.split(".", 1)
        states.append((source, target))
    return states


def notifies(event: dict, source: str | None, target: str | None) -> bool:
    """Whether ``event`` is posted on the tracking issue (see above)."""
    if lifecycle.current_name(event["kind"]) in NOTICE_VERBS:
        return True
    # A wait for an unavailable upstream is announced.
    if _kind(event) in UNAVAILABLE_KINDS:
        return True
    if lifecycle.current_name(event["kind"]) == "verify_upstream_pr" \
            and (event.get("details") or {}).get("renamed_to"):
        return True
    if lifecycle.current_name(event["kind"]) in REMINDER_VERBS \
            or lifecycle.current_name((event.get("details") or {}).get("verb")) in REMINDER_VERBS:
        return True
    if (event.get("to") or {}).get("paused") is True:
        return True
    if lifecycle.current_name(event["kind"]) in OWN_COMMENT_VERBS:
        return False
    kind = state_kind(target)
    if kind in HUMAN_KINDS:
        return target != source or event.get("revision_bumped") is True
    return kind in END_KINDS and target != source


class Api:
    """``reader`` answers the reads until the first write; from then on, and
    without one, they ask GitHub."""

    def __init__(self, token: str, reader: collect.Api | None = None):
        if not token:
            raise LedgerError("App issue token required")
        self.token = token
        self.reader = reader

    def request(self, method: str, path: str, body: dict | None = None):
        if method not in ("GET", "POST", "PATCH", "DELETE") or not path.startswith(f"/repos/{CONTROL_REPO}/issues/") or ".." in path:
            raise LedgerError("invalid ledger API request")
        if method == "GET":
            # A read goes through the HTTP cache of the controller.
            try:
                return (self.reader or collect.Api(self.token)).get(path)
            except collect.CollectError as exc:
                raise LedgerError(f"ledger API HTTP {exc.status}", exc.status) from None
        self.reader = None
        collect.write(method, path, body)
        req = urllib.request.Request("https://api.github.com" + path,
            data=None if body is None else json.dumps(body).encode(), method=method,
            headers={"Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json",
                     "Content-Type": "application/json", "X-GitHub-Api-Version": "2022-11-28"})
        try:
            with urllib.request.urlopen(req, timeout=30) as response:
                raw = response.read(2 * 1024 * 1024 + 1)
        except urllib.error.HTTPError as exc:
            raise LedgerError(f"ledger API HTTP {exc.code}", exc.code) from None
        if len(raw) > 2 * 1024 * 1024:
            raise LedgerError("oversized ledger response")
        return json.loads(raw) if raw else None


def command_receipts(root: Path, issue: int | None = None) -> list[dict]:
    """The newest 512 receipts of the command ledger, or those of the
    tracking issue ``issue`` among all of them."""
    receipts = [json.loads(path.read_text())
                for path in sorted((root / ".state/commands").glob("*.json"))]
    return ([r for r in receipts if r["issue_number"] == issue] if issue is not None
            else receipts)[-512:]


def issue_comments(api: Api, number: int, max_pages: int = 20) -> list[dict]:
    comments = []
    for page in range(1, max_pages + 1):
        suffix = "?per_page=100" if page == 1 else f"?per_page=100&page={page}"
        batch = api.request("GET", f"/repos/{CONTROL_REPO}/issues/{number}/comments{suffix}")
        if not isinstance(batch, list):
            raise LedgerError("issue comment inventory is malformed")
        comments.extend(batch)
        if len(batch) < 100:
            return comments
    raise LedgerError("issue comment inventory exceeded pagination bound")


def issue_gone(api: Api, number: int, error: LedgerError) -> bool:
    """Whether ``error``, a failed read of the comments of tracking issue
    ``number``, means the owner deleted the issue: it answered 404 or 410, and a
    direct read of the issue answers 404 or 410 too. Any other failure is not a
    deletion, and a direct read that fails otherwise raises."""
    if error.status not in (404, 410):
        return False
    try:
        api.request("GET", f"/repos/{CONTROL_REPO}/issues/{int(number)}")
    except LedgerError as direct:
        if direct.status in (404, 410):
            return True
        raise
    return False


def _ci(root: Path, event: dict, own: list[dict]) -> tuple[dict, list[dict]]:
    """The event the entry's CI is about and the CI evidence it names that
    is in the ledger."""
    source = ci_source(event, own)
    runs = []
    for eid in ci_evidence_ids(source):
        path = root / ".state/evidence" / f"{eid}.json"
        if path.is_file() and not path.is_symlink():
            runs.append(json.loads(path.read_text()))
    return source, runs


def ledger_evidence(root: Path) -> frozenset[str]:
    """The identifiers of the evidence records in the ledger."""
    return frozenset(path.stem for path in (root / ".state/evidence").glob("*.json")
                     if path.is_file() and not path.is_symlink())


def publish(root: Path, report: dict, token: str, run_url: str, *,
            contribution: str | None = None, reader: collect.Api | None = None) -> list[dict]:
    """Post the entry of every committed event that has none yet: of
    ``contribution``, or of every contribution. ``reader`` answers the reads
    (``Api``)."""
    api = Api(token, reader)
    folder = contribution_file_id(contribution) if contribution else "*"
    reported = {
        Path(path)
        for path in report.get("written", [])
        if re.fullmatch(r"\.state/events/[A-Za-z0-9_.-]+/[0-9]{8}\.json", path)
    }
    # Projection is recoverable after a failure following the state commit:
    # every tick revisits durable events and hidden markers prevent duplicates.
    durable = {
        path.relative_to(root)
        for path in (root / ".state/events").glob(f"{folder}/*.json")
        if path.is_file() and not path.is_symlink()
    }
    paths = sorted(reported | durable)
    events = {path: json.loads((root / path).read_text()) for path in paths}
    # Whether an event is posted depends on the events before it, so each
    # contribution's events are read in sequence order.
    posted: dict[Path, bool] = {}
    for cid_file in sorted({path.parent.name for path in paths}):
        own = sorted((p for p in paths if p.parent.name == cid_file),
                     key=lambda p: events[p]["sequence"])
        for path, (source, target) in zip(own, event_states([events[p] for p in own])):
            posted[path] = notifies(events[path], source, target)
    receipts = []
    evidence: frozenset[str] | None = None
    comment_cache: dict[int, list[dict] | None] = {}
    for path in paths:
        if not posted[path]:
            # Shown in the event log of the status page only. Not a failure,
            # and never posted later.
            receipts.append({"event": str(path), "status": "status_page_only"})
            continue
        event = events[path]
        cid_file = path.parent.name
        record = json.loads(
            (root / ".state/contributions" / f"{cid_file}.json").read_text())
        number = record["tracking_issue"]["number"]
        marker = f"<!-- upstreaming-ledger:{record['contribution_id']}:{event['sequence']} -->"
        if number not in comment_cache:
            try:
                comment_cache[number] = issue_comments(api, number)
            except LedgerError as error:
                if not issue_gone(api, number, error):
                    raise
                # A deleted tracking issue is never written to; its events stay
                # in the event log of the status page.
                comment_cache[number] = None
        comments = comment_cache[number]
        if comments is None:
            receipts.append({"event": str(path), "status": "issue_deleted"})
            continue
        existing = next((comment for comment in comments if marker in (comment.get("body") or "")), None)
        if existing:
            if (existing.get("user") or {}).get("login") != "riseproject-dev[bot]":
                raise LedgerError("lifecycle ledger marker is not App-authored")
            receipts.append({"event": str(path), "comment_id": existing["id"], "status": "existing"})
            continue
        own = [events[p] for p in paths if p.parent.name == cid_file]
        if evidence is None:
            evidence = ledger_evidence(root)
        body = render(event, record, run_url, ci=_ci(root, event, own), evidence=evidence)
        comment = api.request("POST", f"/repos/{CONTROL_REPO}/issues/{number}/comments", {"body": body})
        observed = api.request("GET", f"/repos/{CONTROL_REPO}/issues/comments/{comment['id']}")
        if observed.get("body") != body or (observed.get("user") or {}).get("login") != "riseproject-dev[bot]":
            raise LedgerError("ledger comment readback or App author mismatch")
        comments.append(observed)
        receipts.append({"event": str(path), "comment_id": observed["id"], "status": "created"})
    return receipts
