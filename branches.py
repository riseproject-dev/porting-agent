# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The fork branches of a contribution.

A fork of the fork organization is shared by every contribution whose
upstream is in its fork network (GitHub allows one fork per network in an
organization), so each contribution develops on branches of its own.
Provisioning allocates them once and the record keeps them:
``fork.upstream_ref``, the branch of the upstream pull request, and
``fork.head_ref``, the development branch, always the upstream branch with
``-dev`` appended, and ``fork.base_ref``, the base of the development PR,
the upstream branch with ``-base`` appended, created at the frozen base, so
the PR never compares against another contribution's history on a shared
fork. Every reader takes them from the record.

The upstream branch is ``<feature>-<upstream owner>``, with
``-<target branch>`` when the request names an upstream target branch;
the repository name is not in it, the fork carries it. When another
contribution of the same fork already holds that name, or the development
or base name beside it, ``-<tracking issue number>`` is appended, and so it
is when the name itself ends in ``-base``, so an upstream or development
branch never ends in ``-base`` and never is another contribution's base
branch. Each part is
lowercased and reduced to ``[a-z0-9-]``, so a name has no ``/`` and never
shares a ref prefix with another branch (a ref ``a`` and a ref ``a/b``
cannot coexist). Contributions provisioned before this kept the branches
``riscv64`` and ``riscv64-dev``, and their development PR keeps its base,
the fork's branch named like the upstream base; the record migration writes
them into their records."""
from __future__ import annotations

import re

# The feature a contribution adds. Every contribution requests riscv64
# support: the record has no field that names another.
FEATURE = "riscv64"
DEV_SUFFIX = "-dev"
BASE_SUFFIX = "-base"
# The branches of the contributions provisioned before per-contribution
# branches: the record migration writes them into the records that lack
# them, and nothing else reads them.
LEGACY_UPSTREAM_REF = FEATURE
LEGACY_DEV_REF = FEATURE + DEV_SUFFIX

# The bound of a part taken from the request, and of a whole name.
PART_MAX = 60
NAME_MAX = 120
NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


def slug(text: str, limit: int = PART_MAX) -> str:
    """``text`` lowercased, every run of characters outside ``[a-z0-9]``
    replaced by one ``-``, without a leading or trailing ``-``, and at most
    ``limit`` characters long."""
    value = re.sub(r"[^a-z0-9]+", "-", str(text).lower()).strip("-")
    return value[:limit].strip("-")


def _shaped(name) -> bool:
    return isinstance(name, str) and len(name) <= NAME_MAX + len(BASE_SUFFIX) \
        and NAME.fullmatch(name) is not None \
        and (name == FEATURE or name.startswith(FEATURE + "-"))


def valid(name) -> bool:
    """Whether ``name`` has the shape of an allocated upstream or
    development branch, the branches a publication or the handoff writes:
    the feature, then dash-separated parts of ``[a-z0-9]``, not ending in
    ``-base``. A branch of the project (its default branch, a release
    branch) and a base branch (``base_of``) never have it."""
    return _shaped(name) and len(name) <= NAME_MAX + len(DEV_SUFFIX) \
        and not name.endswith(BASE_SUFFIX)


def valid_base(name) -> bool:
    """Whether ``name`` is the base branch of an allocated upstream branch,
    which only provisioning writes, once, at the frozen base."""
    return _shaped(name) and name.endswith(BASE_SUFFIX) \
        and valid(name[:-len(BASE_SUFFIX)])


def base_name(upstream: str, target_branch: str | None, feature: str = FEATURE) -> str:
    """The upstream branch of a request before any suffix for uniqueness:
    ``<feature>-<owner>``, and ``-<target branch>`` when the request names
    one."""
    owner = upstream.split("/", 1)[0]
    parts = [slug(feature), slug(owner)]
    if target_branch:
        parts.append(slug(target_branch))
    return "-".join(p for p in parts if p)[:NAME_MAX].strip("-")


def dev_of(upstream_ref: str) -> str:
    """The development branch beside the upstream branch ``upstream_ref``."""
    return upstream_ref + DEV_SUFFIX


def base_of(upstream_ref: str) -> str:
    """The base branch of the development PR beside the upstream branch
    ``upstream_ref``."""
    return upstream_ref + BASE_SUFFIX


def upstream_of(dev_ref: str) -> str | None:
    """The upstream branch beside the development branch ``dev_ref``, or
    ``None`` when ``dev_ref`` is not one."""
    if not valid(dev_ref) or not dev_ref.endswith(DEV_SUFFIX):
        return None
    upstream = dev_ref[:-len(DEV_SUFFIX)]
    return upstream if valid(upstream) else None


def choices(upstream: str, target_branch: str | None, issue: int,
            feature: str = FEATURE) -> tuple[str, str]:
    """The upstream branches a request may be allocated, in order: the base
    name, unless it ends in ``-base``, then the base name with the tracking
    issue number."""
    base = base_name(upstream, target_branch, feature)
    numbered = f"{base[:NAME_MAX - 1 - len(str(issue))].strip('-')}-{int(issue)}"
    return (base, numbered) if valid(base) else (numbered,)


def allocate(upstream: str, target_branch: str | None, issue: int, held,
             feature: str = FEATURE) -> tuple[str, str]:
    """``(development branch, upstream branch)`` for a request, unique on
    its fork: the base name unless another contribution of the fork holds
    it, its development name or its base name (``held``, the branch names
    the other contributions of the fork hold), or it ends in ``-base``; else
    the name with the tracking issue number. Tracking issue numbers are
    unique, so that name is free."""
    held = {h for h in held if isinstance(h, str)}
    names = choices(upstream, target_branch, issue, feature)
    upstream_ref = next((n for n in names[:-1]
                         if not {n, dev_of(n), base_of(n)} & held), names[-1])
    return dev_of(upstream_ref), upstream_ref


def of_fork(fork: dict | None) -> tuple[str | None, str | None]:
    """``(head_ref, upstream_ref)`` a recorded fork names."""
    fork = fork if isinstance(fork, dict) else {}
    return fork.get("head_ref"), fork.get("upstream_ref")


def dev_ref(record: dict) -> str | None:
    """The record's development branch (``fork.head_ref``)."""
    return of_fork(record.get("fork"))[0]


def upstream_ref(record: dict) -> str | None:
    """The record's upstream branch (``fork.upstream_ref``)."""
    return of_fork(record.get("fork"))[1]


def base_ref(record: dict) -> str | None:
    """The base branch of the record's development PR (``fork.base_ref``):
    the upstream branch with ``-base``, or, for a fork provisioned before
    per-contribution branches, the fork's branch named like the upstream
    base."""
    fork = record.get("fork") if isinstance(record.get("fork"), dict) else {}
    return fork.get("base_ref")


def problem(fork: dict | None) -> str | None:
    """Why a recorded fork does not name its branches, or ``None``: an
    upstream branch, the development branch beside it, and a base branch
    that is its base name or, recorded before per-contribution branches, a
    branch of the project."""
    head, up = of_fork(fork)
    if not valid(up) or len(up) > NAME_MAX:
        return f"the record names no valid upstream branch ({str(up)[:60]!r})"
    if head != dev_of(up):
        return (f"the record's development branch {str(head)[:60]!r} is not the upstream "
                f"branch {up!r} with {DEV_SUFFIX!r}")
    base = (fork or {}).get("base_ref")
    if not isinstance(base, str) or not base or _shaped(base) and base != base_of(up):
        return (f"the record's development PR base {str(base)[:60]!r} is not the base branch "
                f"{base_of(up)!r} or a branch of the project")
    return None


def held_on_fork(fork_name: str, contribution_id: str, records, operations=(),
                 open_statuses=()) -> set[str]:
    """The branch names the other contributions of ``fork_name`` hold: those
    their records name, and the development branch (and the upstream and
    base ones beside it) of their provisioning of that fork that is open (a
    status in ``open_statuses``) or confirmed."""
    target = fork_name.lower()
    held: set[str] = set()
    for record in records:
        if record.get("contribution_id") == contribution_id:
            continue
        fork = record.get("fork") or {}
        if (fork.get("name") or "").lower() == target:
            held.update(n for n in (*of_fork(fork), fork.get("base_ref")) if n)
    for op in operations:
        if op.get("kind") == "fork_provision" and op.get("contribution_id") != contribution_id \
                and (op.get("status") in open_statuses or op.get("status") == "confirmed") \
                and ((op.get("target") or {}).get("repository") or "").lower() == target:
            ref = (op.get("target") or {}).get("ref")
            if isinstance(ref, str):
                held.add(ref)
                up = upstream_of(ref)
                if up:
                    held.update((up, base_of(up)))
    return held


def _request(record: dict) -> tuple[str, str | None, int]:
    import intake

    return (record["upstream"]["full_name"],
            intake.requested_target_branch(record.get("tracking_issue") or {}),
            int(record["tracking_issue"]["number"]))


def allowed_dev_refs(record: dict) -> tuple[str, ...]:
    """The development branches the provisioning of ``record`` may name:
    the one its fork records, else those its request may be allocated
    (``choices``)."""
    recorded = dev_ref(record)
    if recorded:
        return (recorded,)
    return tuple(dev_of(name) for name in choices(*_request(record)))


def allocate_for(record: dict, held) -> tuple[str, str]:
    """``(development branch, upstream branch)`` of ``record``: those its
    fork records, else those allocated for its request (``allocate``)."""
    fork = record.get("fork") or {}
    if fork.get("head_ref") and fork.get("upstream_ref"):
        return fork["head_ref"], fork["upstream_ref"]
    return allocate(*_request(record), held)


def fork_branches(fork_name: str, records) -> set[str]:
    """Every branch the records of ``fork_name`` name: the development,
    upstream and base branch of each contribution of the fork."""
    target = fork_name.lower()
    names: set[str] = set()
    for record in records:
        fork = (record or {}).get("fork") if isinstance(record, dict) else None
        fork = fork if isinstance(fork, dict) else {}
        if (fork.get("name") or "").lower() == target:
            names.update(n for n in (*of_fork(fork), fork.get("base_ref"))
                         if isinstance(n, str) and n)
    return names
