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

``classify`` is pure: it reads the run and its jobs as the REST API returns
them. ``tree_version`` is the version of the pipeline code, the one
``reconcile.pipeline_version`` reads from a checkout and
``collect.pipeline_version_at`` from the API."""

from __future__ import annotations

import hashlib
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
# The conclusions of a run that did not end badly, whatever its jobs did.
NOT_ENDED_BADLY = frozenset({"success", "skipped", "neutral"})

# The pre-agent steps, by workflow file, that depend on the contribution: a
# failure in one of them is the contribution's. Every other step before the
# agent is the pipeline's (the setup of gh-aw, the gateway, the tools, and the
# step that resolves the task file and fetches the plan, the history and the
# report the controller committed, at their pinned commit and digest: a
# missing or mismatching one is no fault of the contribution). The
# worker's "Resolve anonymous reproduction image" pulls one fixed image of the
# pipeline (`worker.md`): it is the pipeline's.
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
    (``agent_step_failed``) while the provider answered no request
    (``provider_refusal`` of its agent ``output``), else ``None``."""
    if not agent_step_failed(run, jobs) or not provider_refusal(output):
        return None
    return {"pipeline": True, "job": AGENT_JOB, "step": PROVIDER_STEP,
            "head_sha": run.get("head_sha"), "ended_at": run.get("updated_at")}
