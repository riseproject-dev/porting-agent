# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""One-shot migration: the forks moved to their default name.

Forks were once created in the fork organization under the upstream's
repository name alone (``provisioning.legacy_fork_name``); they are now
named ``<owner>--<repo>`` (``provisioning.default_fork_name``), and the
forks created under the earlier name were renamed to it. A record keeps
the fork name it holds, so every record that still names a fork by its
earlier name is rewritten to the default name.

For every record whose ``fork.name`` is the legacy name of its upstream and
differs from the default name, this migration reads the repository at the
default name, and rewrites ``fork.name`` only when GitHub answers there with
the repository id the record holds: a fork that was not renamed keeps its
record as it is. It appends an event naming both names. Offline (``api`` is
``None``), it rewrites every such record without reading GitHub. The
migration job runs this file once and removes it in the commit that
publishes what it wrote (``migrate``).
"""
from __future__ import annotations

from pathlib import Path

from pipeline import collect, engine, lifecycle, provisioning, schemas, state

MIGRATION = "rename-forks"
KIND = "record_fork_renamed"


def target(record: dict) -> str | None:
    """The default name the fork of ``record`` moves to, or ``None`` when
    the record names no fork at the legacy name of its upstream."""
    fork = record.get("fork") or {}
    name = fork.get("name")
    upstream = (record.get("upstream") or {}).get("full_name")
    if not name or not upstream or "/" not in upstream:
        return None
    new = provisioning.default_fork_name(upstream)
    if name.lower() != provisioning.legacy_fork_name(upstream).lower() or new.lower() == name.lower():
        return None
    return new


def renamed(api, name: str, repository_id) -> bool:
    """Whether GitHub answers at ``name`` with the repository ``repository_id``."""
    try:
        repo = api.get(f"/repos/{name}")
    except collect.CollectError as error:
        if "HTTP 404" in str(error):
            return False
        raise
    return isinstance(repo, dict) and repo.get("id") == repository_id \
        and (repo.get("full_name") or "").lower() == name.lower()


def migrate(root: Path, policy: dict, *, now: str, run: dict | None = None,
            api=None) -> list[str]:
    """Rewrite the records of the checkout ``root`` and return the state
    paths written."""
    root = Path(root)
    store = state.StateStore(root, policy, run=run)
    for rel, record in state._read_kind(root, "contributions"):
        if not isinstance(record, dict) or not record.get("contribution_id"):
            continue
        new_name = target(record)
        if new_name is None:
            continue
        old_name = record["fork"]["name"]
        if api is not None and not renamed(api, new_name, record["fork"].get("repository_id")):
            continue
        new = dict(record, updated_at=now, fork=dict(record["fork"], name=new_name))
        problems = schemas.errors("contribution", new)
        problem = problems[0] if problems else engine.state_problem(new)
        if problem:
            raise state.StateError(f"{rel}: not migrated: {problem}")
        event = lifecycle._event(record, new, KIND, "migration", MIGRATION, now, False)
        event["details"] = {
            "from_state": engine.state_key(record), "to_state": engine.state_key(new),
            "from_fork": old_name, "to_fork": new_name,
            "why": "the fork was renamed from the upstream's repository name to "
                   "<owner>--<repo>"}
        schemas.validate("event", event)
        store.stage("contributions", new)
        store.stage("events", event)
    return store.write_staged()
