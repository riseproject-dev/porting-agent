# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The compiled work-queue policy and the installed one.

The dispatcher's generated lock carries the policy gh-aw v1.2.2 proposes to
the queue on every dispatch (``GH_AW_WORK_QUEUE_POLICY``). gh-aw installs new
worker profiles on demand, but refuses every dispatch once the compiled
policy drops an installed profile (``work_queue_policy_proposal_mismatch``),
for example after a worker workflow is renamed. The dispatcher then
reinstalls the compiled policy as a new Policy epoch once the queue is
quiescent (``scripts/work_queue_policy.cjs``).

This module gives both sides the facts:

* ``proposal`` writes the compiled policy of a lock, with the run's commit
  and repository, for the dispatcher's reinstall step;
* ``status`` tells the controller, from the validating replay of the ledger,
  whether the installed policy is preserved by the compiled one (the check
  gh-aw makes, for any change of the policy and not only a dropped profile),
  whether the queue is quiescent, how much of the pool's capacity is in use,
  and when the installed Policy epoch was published.
"""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path

import yaml

from common import repository_root

DISPATCHER_LOCK = Path(".github/workflows/dispatcher.lock.yml")
POLICY_ENV = "GH_AW_WORK_QUEUE_POLICY"
BUDGET_ENV = "GH_AW_WORK_QUEUE_DISPATCH_BUDGET"
# The only expressions the compiler writes into the policy.
EXPRESSIONS = ("${{ github.sha }}", "${{ github.repository }}")


class PolicyConfigError(ValueError):
    """The lock carries no single, complete compiled queue policy."""


def compiled_text(lock_text: str) -> str:
    """The raw ``GH_AW_WORK_QUEUE_POLICY`` of a generated lock. Every step
    that carries it must carry the same value."""
    lock = yaml.safe_load(lock_text)
    values = set()
    for job in (lock.get("jobs") or {}).values():
        for step in job.get("steps") or []:
            env = step.get("env") or {}
            if any(key.startswith(f"{POLICY_ENV}_") and key != f"{POLICY_ENV}_PARTS"
                   for key in env) or f"{POLICY_ENV}_PARTS" in env:
                raise PolicyConfigError("chunked compiled queue policies are not supported")
            if POLICY_ENV in env:
                values.add(env[POLICY_ENV])
    if len(values) != 1:
        raise PolicyConfigError(f"expected one compiled queue policy, found {len(values)}")
    return values.pop()


def dispatch_budget(lock_text: str) -> int:
    """The dispatch budget of the dispatcher lock (``dispatch-workflow``
    ``max``): the most worker runs one dispatcher run may launch, which gh-aw
    refuses a ``dispatch_next`` to exceed. Every step that carries it must
    carry the same value."""
    lock = yaml.safe_load(lock_text)
    values = set()
    for job in (lock.get("jobs") or {}).values():
        for step in job.get("steps") or []:
            value = (step.get("env") or {}).get(BUDGET_ENV)
            if value is not None:
                values.add(str(value))
    if len(values) != 1 or not next(iter(values)).isdigit() or int(next(iter(values))) < 1:
        raise PolicyConfigError(f"expected one dispatch budget, found {sorted(values)}")
    return int(values.pop())


def compiled_policy(lock_text: str, *, sha: str, repository: str) -> dict:
    """The policy the dispatcher's run proposes, at commit ``sha`` of
    ``repository``."""
    text = compiled_text(lock_text)
    text = text.replace(EXPRESSIONS[0], sha).replace(EXPRESSIONS[1], repository)
    if "${{" in text:
        raise PolicyConfigError("the compiled queue policy names an unsupported expression")
    policy = json.loads(text)
    if not isinstance(policy, dict) or not isinstance(policy.get("pools"), dict):
        raise PolicyConfigError("the compiled queue policy has no pools")
    return policy


def _canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _without_pools(policy: dict) -> dict:
    return {key: value for key, value in policy.items() if key != "pools"}


def _pool_boundary(pool: dict) -> dict:
    """A pool without the fields deployment refreshes: the ref and the logical
    contract of each profile."""
    profiles = {name: {k: v for k, v in profile.items() if k not in ("ref", "logical_contract")}
                for name, profile in (pool.get("profiles") or {}).items()}
    return {**pool, "profiles": profiles}


def _preserves_pool(installed: dict, proposed: dict) -> bool:
    """gh-aw v1.2.2 ``preservesPool``: every installed profile is still
    compiled with the same authority, and the rest of the pool is unchanged.
    The default profile of an installed pool is kept."""
    kept = installed.get("profiles") or {}
    if any(name not in (proposed.get("profiles") or {}) for name in kept):
        return False
    before = _pool_boundary(installed)
    after = _pool_boundary(proposed)
    after["default_profile"] = before.get("default_profile")
    after["profiles"] = {name: after["profiles"][name] for name in before["profiles"]}
    return _canonical(before) == _canonical(after)


def preserved(installed: dict, compiled: dict) -> bool:
    """Whether gh-aw's automatic pool installation accepts ``compiled`` over
    ``installed``, which is the condition under which it does not refuse every
    dispatch (``work_queue_policy_proposal_mismatch``). The same check as
    ``preserved`` of ``scripts/work_queue_policy.cjs``: the policy outside its
    pools is equal, every installed pool is compiled and preserved."""
    if _canonical(_without_pools(installed)) != _canonical(_without_pools(compiled)):
        return False
    pools = compiled.get("pools") or {}
    return all(name in pools and _preserves_pool(pool, pools[name])
               for name, pool in (installed.get("pools") or {}).items())


def dropped_profiles(installed: dict, compiled: dict) -> list[str]:
    """``pool/profile`` of every installed worker profile the compiled policy
    no longer declares, and ``pool`` of every installed pool it drops. gh-aw
    refuses every dispatch while one exists. Profiles the compiled policy
    adds are installed on demand and are not listed."""
    out = []
    pools = compiled.get("pools") or {}
    for name, pool in sorted((installed.get("pools") or {}).items()):
        if name not in pools:
            out.append(name)
            continue
        out.extend(f"{name}/{profile}" for profile in sorted(pool.get("profiles") or {})
                   if profile not in (pools[name].get("profiles") or {}))
    return out


def quiescent(projection: dict) -> bool:
    """gh-aw v1.2.2's quiescence: every Work completed or cancelled with no
    pending barrier, and every dispatch released. Only then may a Policy be
    replaced."""
    works = (projection.get("works") or {}).values()
    dispatches = (projection.get("dispatches") or {}).values()
    return (all(w.get("state") in ("completed", "cancelled") and w.get("barrier") != "pending"
                for w in works)
            and all(d.get("released") for d in dispatches))


POOL = "default"


def capacity(projection: dict, policy: dict, pool: str = POOL) -> dict:
    """The pool's use of the queue's two admission limits, counted as gh-aw
    counts them (``reservationSnapshot``): ``logical`` is the open Claims of
    the pool's Work and ``native`` the dispatches of the pool not yet
    released. ``blocked`` is true when gh-aw admits no further Claim, or no
    further dispatch, for the pool (``capacity_blocked``,
    ``native_capacity_blocked``)."""
    works = projection.get("works") or {}
    logical = 0
    for claim in (projection.get("claims") or {}).values():
        if not isinstance(claim, dict) or claim.get("state") != "open":
            continue
        work = works.get(claim.get("work_id")) or {}
        if (work.get("pool") or POOL) == pool:
            logical += 1
    native = sum(1 for d in (projection.get("dispatches") or {}).values()
                 if isinstance(d, dict) and not d.get("released") and (d.get("pool") or POOL) == pool)
    limits = ((policy or {}).get("pools") or {}).get(pool) or {}
    logical_limit = limits.get("logical_limit")
    native_limit = limits.get("native_limit")
    blocked = ((isinstance(logical_limit, int) and logical >= logical_limit)
               or (isinstance(native_limit, int) and native >= native_limit))
    return {"pool": pool, "logical": logical, "logical_limit": logical_limit,
            "native": native, "native_limit": native_limit, "blocked": blocked}


def installed_at(projection: dict) -> str | None:
    """When the installed Policy epoch was published (ISO 8601), from the
    request that carries its Policy operation."""
    epoch = projection.get("policy_epoch")
    times = [commit.get("at") for commit in (projection.get("requests") or {}).values()
             if commit.get("policy_epoch") == epoch
             and any(op.get("kind") == "Policy" and op.get("epoch") == epoch
                     for op in commit.get("operations") or [])]
    times = [t for t in times if isinstance(t, int)]
    if not times:
        return None
    return datetime.fromtimestamp(min(times) / 1000, tz=timezone.utc).isoformat()


def status(projection: dict, compiled: dict) -> dict:
    """The controller's facts about the queue policy: ``preserved`` (gh-aw
    accepts the compiled policy over the installed one), ``dropped`` (the
    installed profiles the compiled policy drops, for the report),
    ``quiescent``, ``capacity`` (see ``capacity``), ``epoch`` and
    ``installed_at``. A queue with no policy yet is preserved: the first
    submission installs the compiled policy."""
    installed = projection.get("policy")
    dropped = dropped_profiles(installed, compiled) if installed else []
    return {"preserved": preserved(installed, compiled) if installed else True,
            "dropped": dropped, "quiescent": quiescent(projection),
            "capacity": capacity(projection, installed or compiled),
            "epoch": projection.get("policy_epoch"),
            "installed_at": installed_at(projection) if installed else None}


def load_dispatch_budget(root: Path | None = None) -> int:
    """The dispatch budget of the dispatcher lock in the checkout."""
    root = root or repository_root()
    return dispatch_budget((root / DISPATCHER_LOCK).read_text(encoding="utf-8"))


def load_compiled(root: Path | None = None, *, sha: str = "0" * 40,
                  repository: str = "") -> dict:
    """The compiled policy of the dispatcher lock in the checkout."""
    root = root or repository_root()
    return compiled_policy((root / DISPATCHER_LOCK).read_text(encoding="utf-8"), sha=sha,
                           repository=repository)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m queue_policy")
    sub = parser.add_subparsers(dest="command", required=True)
    proposal = sub.add_parser("proposal", help="write the compiled queue policy of a lock")
    proposal.add_argument("--lock", type=Path, default=DISPATCHER_LOCK)
    proposal.add_argument("--sha", required=True)
    proposal.add_argument("--repository", required=True)
    proposal.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    policy = compiled_policy(args.lock.read_text(encoding="utf-8"), sha=args.sha,
                             repository=args.repository)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(policy, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
