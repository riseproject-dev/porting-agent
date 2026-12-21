# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""A run of an agent workflow that failed before its agent ran, for a step
of the pipeline, whose agent was answered no request by the model provider,
or that no runner ever picked up.

The worker and planner runs prepare their agent in
steps that do not depend on the contribution (the gateway, the runner, the
tools) and in a few that do (the checkout of the contribution's fork). A run
that fails in the first kind before ``AGENT_STEP`` is a failure of the
pipeline: it says nothing about the task, so the controller does not charge
the task for it (``lifecycle.PIPELINE_FAILURE``).

A run that never started a job, because it was cancelled while it waited for
a runner or has waited for one for long, is a failure of the pipeline too
(``QUEUE_JOB``): the task is not charged for the time GitHub kept it in the
queue of runners.

A run whose agent step failed while the model provider answered none of its
requests (an exhausted credit balance, a refused key, an outage) is a failure
of the pipeline as well (``PROVIDER_STEP``): the agent never ran a turn, so
the run says nothing about the task. The harness of the agent reports it as
the only item of the agent output (``provider_refusal``).

A run whose agent ran turns and then ended without a Result because the
provider refused a request (``PROVIDER_CUT_STEP``) is a failure of the
pipeline for the same reason: the session did not end by a choice of the
agent. The harness reports only that no Result was emitted (``no_result``);
the refusal is the last event of the session log of the run
(``last_session_event``, ``provider_error``).

``classify`` is pure: it reads the run and its jobs as the REST API returns
them. ``tree_version`` is the version of the pipeline code, the one
``reconcile.pipeline_version`` reads from a checkout and
``collect.pipeline_version_at`` from the API."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Iterable

# The step that runs the agent, once in each of the two lock files.
AGENT_STEP = "Execute Pi CLI"
AGENT_JOB = "agent"
ACTIVATION_JOB = "activation"
SAFE_OUTPUTS_JOB = "safe_outputs"

# The job and steps of a failure of the runner queue: no job of the run ever
# started.
QUEUE_JOB = "queue"
CANCELLED_QUEUED_STEP = "cancelled before any job started"
WAITING_STEP = "no job started: waiting for a runner"
ENDED_QUEUED_STEP = "ended with no job started"
# The step of a failure of the model provider: the agent step failed and the
# harness reported that the provider answered no request. The agent output of
# a run is in the artifact ``OUTPUT_ARTIFACT``, in the file ``OUTPUT_FILE``.
PROVIDER_STEP = "Execute Pi CLI: the model provider answered no request"
OUTPUT_ARTIFACT = "agent-output-fallback"
OUTPUT_FILE = "agent_output.json"
MAX_OUTPUT_BYTES = 1024 * 1024
# What the harness writes, as the only item of the agent output, when every
# request to the provider failed before the agent emitted anything.
_PROVIDER_REFUSAL = re.compile(
    r"All [1-9][0-9]* Pi provider requests failed before safe outputs were emitted\.")
# The step of a session the provider ended: the agent ran turns, then a
# request was refused and the run ended without a Result. The session log of
# a run is in the artifact ``SESSION_ARTIFACT``, in the file ``SESSION_FILE``,
# one event a line; an artifact over ``MAX_SESSION_ARTIFACT_BYTES`` is not
# read.
PROVIDER_CUT_STEP = "Execute Pi CLI: the model provider refused a request and ended the session"
SESSION_ARTIFACT = "agent"
SESSION_FILE = "agent-session.jsonl"
MAX_SESSION_ARTIFACT_BYTES = 32 * 1024 * 1024
MAX_SESSION_EVENT_BYTES = 4 * 1024 * 1024
SESSION_ERROR = "session.error"
# The events the harness writes after the last event of the agent.
_SESSION_CLOSING = frozenset({"session.idle", "session.result", "agent.execution"})
_EVENT_TYPE = re.compile(r'\{\s*"type"\s*:\s*"([A-Za-z0-9_.]+)"')
# The error types of the provider that say nothing about the request the
# agent made: the account, the key, the rate limit or the service. An
# ``invalid_request_error`` is the provider's only for the credit balance.
PROVIDER_ERROR_TYPES = frozenset({
    "authentication_error", "billing_error", "permission_error", "rate_limit_error",
    "api_error", "overloaded_error", "timeout_error"})
_CREDIT_BALANCE = re.compile(r"credit balance", re.IGNORECASE)
# The conclusions of a run that did not end badly, whatever its jobs did.
NOT_ENDED_BADLY = frozenset({"success", "skipped", "neutral"})

# The pre-agent steps, by workflow file, that depend on the contribution: a
# failure in one of them is the contribution's. Every other step before the
# agent is the pipeline's (the setup of gh-aw, the gateway, the tools, and the
# step that resolves the task file and fetches the plan, the history and the
# report the controller committed, at their pinned commit and digest: a
# missing or mismatching one is no fault of the contribution). "Start the
# isolated build daemon" starts the agents' Docker and pulls one fixed image
# of the pipeline (`scripts/build_daemon.sh`): it is the pipeline's.
CONTRIBUTION_STEPS: dict[str, frozenset[str]] = {
    "worker.lock.yml": frozenset({
        "Check out the contribution fork at the expected head (read-only)",
    }),
    "planner.lock.yml": frozenset({
        "Check out the upstream project (read-only)",
    }),
}

# The steps of the `safe_outputs` job, after the agent, whose failure says
# nothing about what the agent delivered, so it is the pipeline's: the step
# that resolves what a trusted check needs from the control repository (the
# task file the dispatch inputs name, at the commit the run runs).
SAFE_OUTPUTS_STEPS: dict[str, frozenset[str]] = {
    "planner.lock.yml": frozenset({
        "Resolve the task of the run for the completeness gate",
    }),
    "worker.lock.yml": frozenset(),
}


def tree_version(lines: Iterable[str]) -> str | None:
    """The version of the pipeline code: the SHA-256 of the lines of the
    top-level git tree (``<mode> <type> <sha>\\t<path>``, as ``git ls-tree``
    prints them) without `.state`, so the state commit of every tick does not
    change it. ``None`` for an empty tree."""
    kept = [line for line in lines if line.partition("\t")[2] != ".state"]
    if not kept:
        return None
    return hashlib.sha256("\n".join(kept).encode()).hexdigest()


def job_started(job: dict) -> bool:
    """Whether a runner ran ``job``: it has a runner, steps, or is running. A
    job that waited for a runner and was cancelled has none of them."""
    return isinstance(job, dict) and bool(
        job.get("runner_id") or job.get("runner_name") or job.get("steps")
        or job.get("status") == "in_progress")


def never_started(jobs: list[dict]) -> bool:
    """Whether no job of a run ever started."""
    return not any(job_started(j) for j in jobs or [])


def classify_unstarted(run: dict, jobs: list[dict], ended_at: str) -> dict | None:
    """The failure of the runner queue of a run that has not completed: no job
    started. ``ended_at`` is the time to count from (when the wait passed
    the bound), since the run has not ended."""
    if not isinstance(run, dict) or run.get("status") == "completed" or not never_started(jobs):
        return None
    return {"pipeline": True, "job": QUEUE_JOB, "step": WAITING_STEP,
            "head_sha": run.get("head_sha"), "ended_at": ended_at}


def classify(run: dict, jobs: list[dict]) -> dict | None:
    """``{"pipeline": True, "job", "step", "head_sha", "ended_at"}`` when ``run`` failed
    before its agent ran for a step of the pipeline, else ``None``:

    * no job of the run ever started, whatever its conclusion is but a
      success (``QUEUE_JOB``), or
    * the run concluded ``failure`` and its ``activation`` job failed in a
      step, or
    * its ``agent`` job failed in a step, ``AGENT_STEP`` did not run
      (skipped or absent), and the first failed step is not a contribution
      step of the workflow, or
    * its ``safe_outputs`` job failed in a step of ``SAFE_OUTPUTS_STEPS``
      of the workflow (the agent ran, and what it delivered is not in
      question: the task file could not be resolved).

    ``None`` for a run that was cancelled after a job started or timed out,
    for a job that failed with no failed step (the runner was lost), for a
    failed agent step, and for a failed contribution step."""
    if isinstance(run, dict) and run.get("status") == "completed" \
            and run.get("conclusion") not in NOT_ENDED_BADLY and never_started(jobs):
        # Whatever the conclusion says (GitHub ends a run it queued for 24
        # hours with `failure`, one a human cancelled with `cancelled`): no
        # job of it ever ran, so it is the runner queue's.
        step = CANCELLED_QUEUED_STEP if run.get("conclusion") == "cancelled" else ENDED_QUEUED_STEP
        return {"pipeline": True, "job": QUEUE_JOB, "step": step,
                "head_sha": run.get("head_sha"), "ended_at": run.get("updated_at")}
    if not isinstance(run, dict) or run.get("status") != "completed" \
            or run.get("conclusion") != "failure":
        return None
    path = str(run.get("path") or "").rsplit("/", 1)[-1].partition("@")[0]
    contribution = CONTRIBUTION_STEPS.get(path)
    if contribution is None:
        # An unknown workflow: every known contribution step counts, so
        # nothing is called a pipeline failure that might be the task's.
        contribution = frozenset().union(*CONTRIBUTION_STEPS.values())
    by_name = {j.get("name"): j for j in jobs if isinstance(j, dict)}
    for name in (ACTIVATION_JOB, AGENT_JOB, SAFE_OUTPUTS_JOB):
        job = by_name.get(name)
        if not isinstance(job, dict) or job.get("conclusion") != "failure":
            continue
        steps = [s for s in job.get("steps") or [] if isinstance(s, dict)]
        failed = next((s for s in steps if s.get("conclusion") == "failure"), None)
        if failed is None:
            return None      # a lost runner: no step failed
        if name == SAFE_OUTPUTS_JOB:
            if failed.get("name") not in SAFE_OUTPUTS_STEPS.get(path, frozenset()):
                return None
        if name == AGENT_JOB:
            agent = next((s for s in steps if s.get("name") == AGENT_STEP), None)
            if agent is not None and agent.get("conclusion") not in ("skipped", None):
                return None  # the agent ran (or was cancelled)
            if failed.get("name") in contribution:
                return None
        return {"pipeline": True, "job": name, "step": str(failed.get("name")),
                "head_sha": run.get("head_sha"), "ended_at": run.get("updated_at")}
    return None


def agent_step_failed(run: dict, jobs: list[dict]) -> bool:
    """Whether ``run`` concluded ``failure`` with its ``agent`` job failed in
    ``AGENT_STEP`` and in no step before it: the agent was started."""
    if not isinstance(run, dict) or run.get("status") != "completed" \
            or run.get("conclusion") != "failure":
        return False
    job = next((j for j in jobs or [] if isinstance(j, dict) and j.get("name") == AGENT_JOB), None)
    if job is None or job.get("conclusion") != "failure":
        return False
    failed = next((s for s in job.get("steps") or []
                   if isinstance(s, dict) and s.get("conclusion") == "failure"), None)
    return failed is not None and failed.get("name") == AGENT_STEP


def agent_steps_unlisted(run: dict, jobs: list[dict]) -> bool:
    """Whether ``run`` concluded ``failure`` with its ``agent`` job ended
    (``failure`` or ``success``) while GitHub lists none of its steps. For a
    while after a run ends, the jobs API can return its jobs with an empty
    ``steps``: which step failed is then unknown, and only the agent output
    or the session log of the run can say that the agent ran."""
    if not isinstance(run, dict) or run.get("status") != "completed" \
            or run.get("conclusion") != "failure":
        return False
    job = next((j for j in jobs or [] if isinstance(j, dict) and j.get("name") == AGENT_JOB), None)
    return job is not None and job.get("conclusion") in ("failure", "success") \
        and not job.get("steps")


def provider_refusal(output: object) -> bool:
    """Whether ``output``, the agent output of a run (``OUTPUT_FILE``), says
    that the model provider answered no request: its only item is the
    ``report_incomplete`` of the harness, an ``infrastructure_error`` whose
    details start with the sentence of ``_PROVIDER_REFUSAL``. An output with
    any other item, or with another report, is the agent's own."""
    items = output.get("items") if isinstance(output, dict) else None
    if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
        return False
    item = items[0]
    return item.get("type") == "report_incomplete" \
        and item.get("reason") == "infrastructure_error" \
        and isinstance(item.get("details"), str) \
        and _PROVIDER_REFUSAL.match(item["details"]) is not None


def classify_provider(run: dict, jobs: list[dict], output: object) -> dict | None:
    """The failure of the pipeline of a run whose agent step failed
    (``agent_step_failed``), or whose agent job ended with no step listed
    (``agent_steps_unlisted``), while the provider answered no request
    (``provider_refusal`` of its agent ``output``, which only the harness of
    a started agent writes), else ``None``."""
    if not (agent_step_failed(run, jobs) or agent_steps_unlisted(run, jobs)) \
            or not provider_refusal(output):
        return None
    return {"pipeline": True, "job": AGENT_JOB, "step": PROVIDER_STEP,
            "head_sha": run.get("head_sha"), "ended_at": run.get("updated_at")}


def agent_succeeded(run: dict, jobs: list[dict]) -> bool:
    """Whether ``run`` concluded ``failure`` while its ``agent`` job
    succeeded with ``AGENT_STEP`` run: the agent ended by itself and a later
    job failed the run."""
    if not isinstance(run, dict) or run.get("status") != "completed" \
            or run.get("conclusion") != "failure":
        return False
    job = next((j for j in jobs or [] if isinstance(j, dict) and j.get("name") == AGENT_JOB), None)
    if job is None or job.get("conclusion") != "success":
        return False
    return any(isinstance(s, dict) and s.get("name") == AGENT_STEP
               and s.get("conclusion") == "success" for s in job.get("steps") or [])


def no_result(output: object) -> bool:
    """Whether ``output``, the agent output of a run, says only that the
    agent emitted no Result: its only item is the ``report_incomplete`` of
    the harness for a missing terminal safe output."""
    items = output.get("items") if isinstance(output, dict) else None
    if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
        return False
    return items[0].get("type") == "report_incomplete" \
        and items[0].get("reason") == "missing_terminal_safe_output"


def last_session_event(lines: Iterable[str]) -> dict | None:
    """The last event of the agent in the session log ``lines`` (one JSON
    event a line), the closing events of the harness left out
    (``_SESSION_CLOSING``): the parsed event when it is a ``SESSION_ERROR``
    of at most ``MAX_SESSION_EVENT_BYTES``, else ``None``. Only that event is
    parsed; the type of every other is read from the start of its line."""
    last = None
    for line in lines:
        found = _EVENT_TYPE.match(line[:200].lstrip())
        kind = found.group(1) if found else None
        if kind in _SESSION_CLOSING or (kind is None and not line.strip()):
            continue
        last = line if kind == SESSION_ERROR and len(line) <= MAX_SESSION_EVENT_BYTES else None
    if last is None:
        return None
    try:
        event = json.loads(last)
    except ValueError:
        return None
    return event if isinstance(event, dict) and event.get("type") == SESSION_ERROR else None


def provider_error(event: object) -> bool:
    """Whether the session error ``event`` is a refusal of the provider that
    says nothing about the request: ``data.error`` holds the error envelope
    of the provider, after an optional HTTP status, with a type of
    ``PROVIDER_ERROR_TYPES``, or an ``invalid_request_error`` about the
    credit balance."""
    data = event.get("data") if isinstance(event, dict) else None
    text = data.get("error") if isinstance(data, dict) else None
    if not isinstance(text, str) or "{" not in text:
        return False
    try:
        envelope = json.loads(text[text.index("{"):])
    except ValueError:
        return False
    error = envelope.get("error") if isinstance(envelope, dict) else None
    if envelope.get("type") != "error" or not isinstance(error, dict):
        return False
    if error.get("type") in PROVIDER_ERROR_TYPES:
        return True
    return error.get("type") == "invalid_request_error" \
        and isinstance(error.get("message"), str) \
        and _CREDIT_BALANCE.search(error["message"]) is not None


def classify_provider_cut(run: dict, jobs: list[dict], output: object,
                          event: object) -> dict | None:
    """The failure of the pipeline of a run whose agent ran
    (``agent_succeeded`` or ``agent_step_failed``, or its agent job ended
    with no step listed, ``agent_steps_unlisted``) and emitted no Result
    (``no_result`` of its agent ``output``) because the provider refused a
    request: the last ``event`` of its session is a ``provider_error``. Else
    ``None``."""
    if not (agent_succeeded(run, jobs) or agent_step_failed(run, jobs)
            or agent_steps_unlisted(run, jobs)) \
            or not no_result(output) or not provider_error(event):
        return None
    return {"pipeline": True, "job": AGENT_JOB, "step": PROVIDER_CUT_STEP,
            "head_sha": run.get("head_sha"), "ended_at": run.get("updated_at")}
