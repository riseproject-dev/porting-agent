# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The fork branches of a contribution.

Every contribution has a fork of its own in the fork organization, one per
upstream repository, and the same two branches on it: development happens on
``riscv64-dev`` (``DEV_REF``), the worker's patches, the development PR and
its CI, and the upstream pull request comes from ``riscv64``
(``UPSTREAM_REF``), which only the trusted handoff creates or replaces, from
the reviewed non-debug series of the development branch. The development PR
is ``riscv64-dev`` into the fork's branch named like the upstream base
(``upstream.base_ref``). Every reader takes the names from here, and every
automated write of a branch is to one of these two names (``valid``), never
to a branch of the project."""
from __future__ import annotations

DEV_REF = "riscv64-dev"
UPSTREAM_REF = "riscv64"


def valid(name) -> bool:
    """Whether ``name`` is a branch an automated writer may write: the
    development branch or the upstream branch. A branch of the project (its
    default branch, the base of the development PR, a release branch) never
    is."""
    return name in (DEV_REF, UPSTREAM_REF)


def problem(fork: dict | None) -> str | None:
    """Why a recorded fork does not develop on the development branch, or
    ``None``."""
    head = (fork or {}).get("head_ref")
    if head != DEV_REF:
        return f"the record names the development branch {str(head)[:60]!r}, not {DEV_REF!r}"
    return None
