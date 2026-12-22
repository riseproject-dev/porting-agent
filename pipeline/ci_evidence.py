# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""CI observation and evidence normalization (plan sections 6.2, 11.4, 14.3).

Only executed, matching jobs count. The collector supplies the latest checks
shown on the pull request web UI from ``pull_request`` workflow runs. Missing,
skipped, neutral, cancelled, approval-required (``action_required``) and stale
jobs, and jobs that lost their runner, never count as riscv64 build or test
success. Duplicate check names are kept apart by job ID.
"""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass, field
from typing import Any, Iterable

SUCCESS = "success"
NOT_EXECUTED = frozenset({"skipped", "neutral", "cancelled", "action_required", "stale", None})
# Disposable forks intentionally lack package publishing credentials and OIDC
# trust. Those jobs may fail naturally and do not invalidate build/test CI.
CREDENTIALLESS_JOB_MARKERS = ("publish", "upload_pypi", "upload to pypi", "validate-release-request")
# Why GitHub cancelled a job, read from the annotations of the job
# (``collect.classify_interruptions``), in this order: the first cause one of
# whose messages a job carries is its cause. Anchored: a message matches only
# from its start. The text is only matched, never stored or rendered.
CANCEL_CAUSES = (
    # A sibling of the strategy matrix failed (`fail-fast`).
    ("fail_fast", re.compile(r"The strategy configuration was canceled because ")),
    # A newer run of the same `concurrency` group replaced the run.
    ("concurrency", re.compile(r"Canceling since a higher priority waiting request for ")),
    # GitHub does not offer the runner the job asks for.
    ("unsupported_runner", re.compile(r"The configuration '[^'\n]{1,200}' is not supported")),
    # No runner of the kind the job asks for took it.
    ("no_runner", re.compile(r"The job was not acquired by Runner of type [^\n]{1,100}? even after "
                             r"multiple attempts")),
)
# The cause of a cancelled job none of whose annotations is one of
# ``CANCEL_CAUSES`` (a cancel by hand, a timeout of the whole run).
UNKNOWN_CANCEL = "unknown"
# The causes of a cancel that are no outcome of the job: the job is no job
# at all, like a skipped one. Every other cancel interrupts it.
IGNORED_CANCELS = frozenset({"fail_fast", "concurrency"})
CANCEL_CAUSE_NAMES = (*(name for name, _ in CANCEL_CAUSES), UNKNOWN_CANCEL)
# The runner labels some runner of a fork serves: the standard GitHub-hosted
# runners, the generic self-hosted labels of the riscv64 runners
# (``self-hosted``, ``linux``) and the riscv64 labels. A label matches whole,
# ignoring case. Any other label (a larger runner such as
# ``windows-2022-8-core``, which only the upstream organization defines, or
# a self-hosted label of the upstream project, ``x64`` and ``arm64`` among
# them, since the only self-hosted runners of a fork are riscv64) is served
# by no runner of a fork, and GitHub keeps a job that asks for it queued for
# 24 hours.
SERVED_RUNNER_LABEL = re.compile(
    r"ubuntu-latest|ubuntu-slim|ubuntu-\d{2}\.\d{2}(-arm)?"
    r"|windows-latest|windows-\d{4}(-vs\d{4})?|windows-11(-vs\d{4})?-arm"
    r"|macos-latest(-large|-xlarge)?|macos-\d+(-large|-xlarge|-intel|-arm64)?"
    r"|xcode-\d+(-xlarge)?"
    r"|self-hosted|linux|.*riscv.*", re.IGNORECASE)
# The labels of the standard hosted images GitHub removed (absent from the
# images of the README of ``actions/runner-images``): served by no runner
# either, and a job that asks for one stays queued for 24 hours. It names the
# removed images, so a new image is waited for before anyone lists it.
RETIRED_RUNNER_LABEL = re.compile(
    r"ubuntu-(16|18|20)\.04|windows-(2016|2019)"
    r"|macos-1[0-4](-large|-xlarge|-intel|-arm64)?", re.IGNORECASE)
# How long a job of a fork waits queued, never started, on a label no
# runner of the fork serves before it is read as cancelled for an
# unsupported runner (``mark_unserved``).
UNSERVED_RUNNER_MINUTES = 60


def unserved_labels(labels: Iterable[Any]) -> list[str]:
    """The labels of ``labels`` that no runner of a fork serves
    (``SERVED_RUNNER_LABEL``, less ``RETIRED_RUNNER_LABEL``)."""
    return [label for label in labels
            if isinstance(label, str) and (not SERVED_RUNNER_LABEL.fullmatch(label)
                                           or RETIRED_RUNNER_LABEL.fullmatch(label))]


def mark_unserved(jobs: Iterable[dict], now: str) -> list[dict]:
    """Read each job of ``jobs`` that is ``queued`` with no runner, has
    waited ``UNSERVED_RUNNER_MINUTES`` since it was queued (``started_at``,
    which GitHub sets when it queues a job) at ``now``, and asks for a label
    no runner of a fork serves, as cancelled for ``unsupported_runner``: the
    job never runs, and the repair disables it on the fork like a job GitHub
    cancelled for that cause. Each job marked is changed in place and
    returned."""
    from datetime import datetime, timedelta

    marked = []
    for job in jobs:
        if job.get("status") != "queued" or job.get("runner_name") \
                or not unserved_labels(job.get("labels") or []) or not job.get("started_at"):
            continue
        waited = datetime.fromisoformat(now) - datetime.fromisoformat(job["started_at"])
        if waited < timedelta(minutes=UNSERVED_RUNNER_MINUTES):
            continue
        job.update(status="completed", conclusion="cancelled", runner_lost=False,
                   cancel_cause="unsupported_runner", unserved=True)
        marked.append(job)
    return marked


def cancel_cause(messages: Iterable[Any]) -> str:
    """The cause of a cancelled job that carries the annotation ``messages``:
    the first of ``CANCEL_CAUSES`` one of them matches, else
    ``UNKNOWN_CANCEL``."""
    texts = [m for m in messages if isinstance(m, str)]
    for name, pattern in CANCEL_CAUSES:
        if any(pattern.match(text) for text in texts):
            return name
    return UNKNOWN_CANCEL


@dataclass
class CiVerdict:
    state: str                     # passed | failed | pending | not_executed | access_wait | missing
    executed_jobs: list[dict] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    # The required jobs that were interrupted (``job_interrupted``) and the
    # other blocking jobs that lost their runner, and the
    # latest attempt of each workflow run on the head, by run id.
    interrupted_jobs: list[dict] = field(default_factory=list)
    attempts: dict[int, int] = field(default_factory=dict)
    # While ``pending``: what is unfinished, a job by name with its status
    # and start, or a run by workflow path when none of its listed jobs is.
    unfinished: list[str] = field(default_factory=list)


def job_executed(job: dict) -> bool:
    """Whether ``job`` executed. A job that lost its runner (``runner_lost``,
    set only when the snapshot classified it) did not."""
    return job.get("status") == "completed" and job.get("conclusion") not in NOT_EXECUTED \
        and bool(job.get("started_at")) and not job.get("runner_lost")


def job_interrupted(job: dict) -> bool:
    """Whether ``job`` was interrupted: completed and cancelled, for a cause
    that is not one of ``IGNORED_CANCELS``, or failed after it lost its
    runner. A ``timed_out`` job executed; a job cancelled by the fail-fast
    strategy of its matrix or by a concurrency group did neither."""
    return job.get("status") == "completed" and (
        (job.get("conclusion") == "cancelled"
         and job.get("cancel_cause") not in IGNORED_CANCELS)
        or bool(job.get("runner_lost")))


def job_cancelled(job: dict) -> bool:
    """Whether ``job`` was interrupted by a cancel (``job_interrupted``), not
    by the loss of its runner."""
    return job_interrupted(job) and job.get("conclusion") == "cancelled"


def latest_attempts(runs: Iterable[dict]) -> list[dict]:
    """Newest attempt of each exact workflow run.

    GitHub may register the same workflow more than once for one head (for
    example, once for a push and again when a pull request is opened). Those
    are independent runs and all remain relevant. A rerun keeps its run ID and
    increments ``run_attempt``.
    """
    best: dict[int, dict] = {}
    for r in runs:
        k = r["id"]
        if k not in best or r["run_attempt"] > best[k]["run_attempt"]:
            best[k] = r
    return list(best.values())


def _check_every_job(v: CiVerdict, jobs: list[dict]) -> None:
    """The rule without a required job pattern: every executed job of the
    latest attempts passed (a failure is already a problem of the caller),
    a cancelled job or one that lost its runner did not execute, and at
    least one job executed."""
    executed = [j for j in jobs if j.get("status") == "completed" and job_executed(j)]
    for j in jobs:
        if j.get("status") != "completed" or job_executed(j) or not job_interrupted(j):
            continue
        how = "lost its runner" if j.get("runner_lost") else j.get("conclusion")
        v.problems.append(f"job {j['name']!r} did not execute ({how})")
        v.interrupted_jobs.append(j)
    v.executed_jobs.extend(j for j in executed if j.get("conclusion") == SUCCESS)
    if not executed and not any(j.get("status") != "completed" for j in jobs):
        v.problems.append("no job executed on this head")


def evaluate(*, runs: list[dict], jobs_by_run: dict[int, list[dict]], head_sha: str,
             required_job_patterns: list[str], expected_wheels: list[str],
             produced_wheels: list[str], required_runner_label: str | None = None) -> CiVerdict:
    """Decide what the observed CI establishes for ``head_sha``.

    ``required_job_patterns`` are substrings identifying the build and test
    jobs a recorded target contract requires, in any language; each must
    match a job that executed and passed. The collector supplies only the
    latest pull-request checks visible on the pull request web UI. When the
    list is empty (no contract is recorded, or it names no pattern), every
    supplied job is required: each executed job must succeed and at least
    one must have executed. A skipped, neutral or
    stale job is no job at all, as for any job no pattern names; a
    cancelled job, or one that lost its runner, did not execute and is
    interrupted (``not_executed``), because a part-cancelled run never
    passes. A job of a credential-less kind (publishing) never counts.
    ``expected_wheels`` applies to a contract that names Python wheels
    only. A run for another SHA is ignored: evidence is bound to the exact
    head that ran.
    """
    v = CiVerdict(state="missing")
    relevant = [r for r in latest_attempts(runs) if r.get("head_sha") == head_sha]
    v.attempts = {r["id"]: r["run_attempt"] for r in relevant}
    if not relevant:
        v.problems.append("no workflow run for this head")
        return v
    if any(r.get("conclusion") == "action_required" for r in relevant):
        v.state = "access_wait"
        v.problems.append("a run needs approval; wait for the responsible human")
        return v
    all_jobs = [j for r in relevant for j in jobs_by_run.get(r["id"], [])]
    # GitHub can leave a workflow run queued after a refused rerun even though
    # every job of its latest attempt is terminal. In that contradictory
    # state the jobs are the usable verdict: treating the parent run as
    # pending would leave the contribution waiting forever. Only an
    # interrupted job makes it so: a running workflow lists a job once the
    # jobs it needs are done, so an unfinished run whose listed jobs all
    # passed may still start more jobs, and it stays pending.
    unfinished_runs = []
    for run in relevant:
        jobs = jobs_by_run.get(run["id"], [])
        jobs_are_terminal = bool(jobs) and all(j.get("status") == "completed" for j in jobs) \
            and any(job_interrupted(j) for j in jobs)
        if run.get("status") != "completed" and not jobs_are_terminal:
            unfinished_runs.append(run)
    pending = unfinished_runs + [j for j in all_jobs if j.get("status") != "completed"]
    blocking = [j for j in all_jobs
                if not any(marker in j.get("name", "").lower() for marker in CREDENTIALLESS_JOB_MARKERS)]
    blocking_failures = [j for j in blocking
                         if job_executed(j) and j.get("conclusion") != SUCCESS]
    for j in blocking_failures:
        v.problems.append(f"job {j['name']!r} failed ({j.get('conclusion')})")
    # A blocking job that failed after it lost its runner did not execute,
    # but it is not a pass either: unclassified, the same CI reads as failed.
    # It is interrupted, whether or not a required pattern names it.
    required = [j for j in all_jobs if any(pat in j["name"] for pat in required_job_patterns)]
    if not required_job_patterns:
        required = list(blocking)
        _check_every_job(v, blocking)
    for j in blocking:
        if j.get("status") == "completed" and j.get("runner_lost") \
                and not any(j is r for r in required):
            v.problems.append(f"job {j['name']!r} did not execute (lost its runner)")
            v.interrupted_jobs.append(j)
    # When the contract names a runner label, success means the job ran on
    # it: a job only matches when its name matches and it ran on that label.
    for pat in required_job_patterns:
        matching = [j for j in all_jobs if pat in j["name"]]
        if not matching:
            v.problems.append(f"required job {pat!r} absent")
            continue
        for j in matching:
            if j.get("status") != "completed":
                continue
            if not job_executed(j):
                v.problems.append(f"job {j['name']!r} did not execute ({j.get('conclusion')})")
                if job_interrupted(j):
                    v.interrupted_jobs.append(j)
            elif j["conclusion"] != SUCCESS:
                v.problems.append(f"job {j['name']!r} failed ({j['conclusion']})")
            else:
                v.executed_jobs.append(j)
            labels = j.get("labels") or []
            if required_runner_label and job_executed(j) and required_runner_label not in labels:
                # Runner topology is project-specific. Dedicated native rows
                # pin a label; shared QEMU/cross matrices deliberately do not.
                v.problems.append(
                    f"job {j['name']!r} failed runner-label check {required_runner_label!r}: labels {labels}")
    missing_wheels = sorted(set(expected_wheels) - set(produced_wheels))
    if missing_wheels:
        v.problems.append(f"expected wheels not produced: {', '.join(missing_wheels)}")
    # Do not launch a repair while any exact-head run is incomplete. GitHub's
    # jobs and artifact registration are eventually consistent, so absence is
    # missing evidence rather than a model-actionable failure. Only a terminal,
    # executed job failure (or a terminal executed runner-contract mismatch)
    # can produce ``failed``.
    if pending:
        v.state = "pending"
        v.unfinished = _unfinished(unfinished_runs, all_jobs)
    elif blocking_failures or any("failed runner-label check" in p for p in v.problems):
        v.state = "failed"
    elif any("did not execute" in p for p in v.problems):
        v.state = "not_executed"
    elif v.problems:
        v.state = "missing"
    else:
        v.state = "passed"
    return v


def _unfinished(runs: list[dict], jobs: list[dict]) -> list[str]:
    """What keeps a verdict ``pending``: each unfinished job, with its status
    and start, and each unfinished run none of whose listed jobs is."""
    out = [f"job {j['name']!r} {j.get('status')}"
           + (f" since {j['started_at']}" if j.get("started_at") else "")
           for j in jobs if j.get("status") != "completed"]
    for r in runs:
        if not any(j.get("run_id") == r["id"] and j.get("status") != "completed" for j in jobs):
            out.append(f"run {r.get('path') or r.get('name') or r['id']!r} {r.get('status')}"
                       + (f" since {r['created_at']}" if r.get("created_at") else ""))
    return out


def evidence_record(*, evidence_id: str, contribution_id: str, policy_version: str,
                    collected_at: str, repository: dict, run: dict, jobs: list[dict],
                    base_sha: str | None, test_merge_sha: str | None,
                    expected_wheels: list[str], artifacts: list[dict], verdict: CiVerdict,
                    debug_present: bool, limitations: list[str]) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "evidence_id": evidence_id,
        "contribution_id": contribution_id,
        "kind": "ci",
        "policy_version": policy_version,
        "collected_at": collected_at,
        "summary": f"{run['path']} run {run['id']} attempt {run['run_attempt']}: {verdict.state}",
        "limitations": limitations + verdict.problems,
        "debug_present": debug_present,
        "ci": {
            "repository_id": repository["id"],
            "repository": repository["full_name"],
            "head_sha": run["head_sha"],
            "base_sha": base_sha,
            "test_merge_sha": test_merge_sha,
            "workflow_id": run["workflow_id"],
            "workflow_path": run["path"],
            "workflow_sha": run.get("workflow_sha"),
            "event": run["event"],
            "run_id": run["id"],
            "run_attempt": run["run_attempt"],
            "jobs": [_evidence_job(j) for j in sorted(jobs, key=lambda j: j["id"])],
            "expected_wheels": expected_wheels,
            "artifacts": artifacts,
        },
    }


def _evidence_job(job: dict) -> dict[str, Any]:
    """A job of CI evidence. A job the snapshot classified (it carries
    ``runner_lost``) and that was interrupted is marked ``interrupted``, and
    a cancelled job it classified records its ``cancel_cause``; an
    unclassified snapshot records exactly the fields it always did."""
    out = {"job_id": job["id"], "name": job["name"], "status": job["status"],
           "conclusion": job.get("conclusion"), "executed": job_executed(job),
           "runner_labels": job.get("labels") or []}
    if "runner_lost" in job and job_interrupted(job):
        out["interrupted"] = True
    if job.get("cancel_cause") in CANCEL_CAUSE_NAMES and job.get("conclusion") == "cancelled":
        out["cancel_cause"] = job["cancel_cause"]
    return out


_RUNNER_LABEL_PROBLEM = re.compile(r"^job '(.+)' failed runner-label check ")


def for_clean_head(evidence: dict, *, candidate: str, ref: str, dev_ref: str) -> dict:
    """The failing evidence of CI on a clean head, as evidence of the
    development head ``candidate`` on ``dev_ref`` it was built from; CI ran
    on ``ref``.

    Evidence of ``candidate`` itself is returned unchanged. Otherwise a copy
    records ``ci.candidate_head_sha`` and a first limitation, written by the
    pipeline from commit ids and branch names only, that says where CI ran,
    so the repair task learns it; ``evidence`` is not changed."""
    if evidence["ci"]["head_sha"] == candidate:
        return evidence
    out = copy.deepcopy(evidence)
    out["ci"]["candidate_head_sha"] = candidate
    out["limitations"] = [
        f"CI ran on the clean head {out['ci']['head_sha']} of `{ref}`: the series of "
        f"{candidate} on `{dev_ref}` without its debug commits",
        *(out.get("limitations") or [])]
    return out


def failing_job(evidence: dict | None, head_sha: str | None) -> str | None:
    """The failing CI job recorded for ``head_sha``: the first executed
    blocking job in ``evidence`` of that head, or of the clean head built
    from it (``ci.candidate_head_sha``, see ``for_clean_head``), that did not
    succeed, else the first job the evidence names as failing the
    runner-label check, else the first blocking job it records as cancelled
    and interrupted (``record_ci_cancelled``). ``None`` for evidence of
    another head, for passing evidence, and for evidence that is not CI
    evidence (review feedback, a rehearsal). The job decides which row
    requests the repair, and is named in its event."""
    if not evidence or evidence.get("kind") != "ci" or not head_sha:
        return None
    ci = evidence.get("ci") or {}
    if head_sha not in (ci.get("head_sha"), ci.get("candidate_head_sha")):
        return None

    def blocking(job: dict) -> bool:
        name = str(job.get("name") or "").lower()
        return not any(marker in name for marker in CREDENTIALLESS_JOB_MARKERS)

    jobs = ci.get("jobs") or []
    for job in jobs:
        if job.get("executed") and job.get("conclusion") != SUCCESS and blocking(job):
            return str(job.get("name") or "") or "unnamed job"
    for problem in evidence.get("limitations") or []:
        match = _RUNNER_LABEL_PROBLEM.match(str(problem))
        if match:
            return match.group(1)
    for job in jobs:
        if job.get("interrupted") and job.get("conclusion") == "cancelled" and blocking(job):
            return str(job.get("name") or "") or "unnamed job"
    return None


def cancelled_jobs(evidence: dict | None) -> list[dict]:
    """The blocking jobs of CI ``evidence`` recorded as cancelled and
    interrupted, each with its name and the cause of the cancel
    (``CANCEL_CAUSES``, ``UNKNOWN_CANCEL`` when none was recorded), by job
    id: what a repair after ``record_ci_cancelled`` reads. A job cancelled by
    the fail-fast strategy of its matrix or by a concurrency group is no
    outcome and is not one of them."""
    if not evidence or evidence.get("kind") != "ci":
        return []
    out = []
    for job in (evidence.get("ci") or {}).get("jobs") or []:
        name = str(job.get("name") or "")
        if job.get("interrupted") and job.get("conclusion") == "cancelled" \
                and not any(marker in name.lower() for marker in CREDENTIALLESS_JOB_MARKERS):
            out.append({"name": name, "cause": job.get("cancel_cause") or UNKNOWN_CANCEL,
                        "runner_labels": list(job.get("runner_labels") or [])})
    return out


def failed_job_ids(evidence: dict | None) -> frozenset[int]:
    """The ids of the jobs of CI ``evidence`` that executed and did not
    succeed, the jobs ``failing_job`` considers (the credentialless ones
    excluded). GitHub gives every run attempt new job ids, so these ids name
    a failure of one attempt. Empty for evidence that is not CI evidence."""
    if not evidence or evidence.get("kind") != "ci":
        return frozenset()
    ids = set()
    for job in (evidence.get("ci") or {}).get("jobs") or []:
        name = str(job.get("name") or "")
        if job.get("executed") and job.get("conclusion") != SUCCESS \
                and not any(marker in name.lower() for marker in CREDENTIALLESS_JOB_MARKERS) \
                and isinstance(job.get("job_id"), int):
            ids.add(job["job_id"])
    return frozenset(ids)


def failure_recorded(new: dict, recorded: dict | None) -> bool:
    """Whether the failure of CI evidence ``new`` is already recorded by
    ``recorded``, the evidence the record names as its last CI evidence.

    The evidence id names the newest run of the head, not the failing run,
    so when ``recorded`` is CI evidence of the same head and ``new`` has
    failing jobs, the failure is recorded when every failing job of ``new``
    failed in ``recorded``: a rerun of the failing run (new job ids) is a new
    failure, and a new passing run leaves the failure recorded. Otherwise
    (``recorded`` of another head, or ``new`` without a failing job, as for a
    failure of the runner-label check alone) the evidence ids are
    compared; a caller whose ``recorded`` is missing from the store compares
    the id the record names itself."""
    failed = failed_job_ids(new)
    if failed and recorded is not None and recorded.get("kind") == "ci" \
            and (recorded.get("ci") or {}).get("head_sha") == (new.get("ci") or {}).get("head_sha"):
        return failed <= failed_job_ids(recorded)
    return recorded is not None and new["evidence_id"] == recorded.get("evidence_id")
