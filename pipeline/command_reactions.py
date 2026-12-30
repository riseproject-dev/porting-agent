# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Project durable command results to idempotent terminal reactions."""
from __future__ import annotations

import time
from pathlib import Path

from pipeline import collect
from pipeline.common import CONTROL_REPO
from pipeline.status_ledger import Api, LedgerError, command_receipts


def _retry(call, attempts: int = 4):
    delay = 1
    for attempt in range(attempts):
        try:
            return call()
        except (LedgerError, OSError):
            if attempt + 1 == attempts:
                raise
            time.sleep(delay)
            delay *= 2


def publish(root: Path, token: str, *, issue: int | None = None,
            reader: collect.Api | None = None) -> list[dict]:
    """React to every answered command, or to those of the tracking issue
    ``issue``. ``reader`` answers the reads (``status_ledger.Api``)."""
    api = Api(token, reader)
    results = []
    receipts = command_receipts(root, issue)
    terminal = {"accepted": "+1", "rejected": "-1"}
    bot = "riseproject-dev[bot]"
    for receipt in receipts:
        target = terminal.get(receipt.get("result"))
        if target is None:
            continue
        opposite = "-1" if target == "+1" else "+1"
        comment_id = int(receipt["comment_id"])
        endpoint = f"/repos/{CONTROL_REPO}/issues/comments/{comment_id}/reactions"
        reactions = _retry(lambda: api.request("GET", endpoint + "?per_page=100"))
        removed_opposite = False
        for item in reactions:
            if item.get("content") == opposite and (item.get("user") or {}).get("login") == bot:
                reaction_id = item.get("id")
                if not isinstance(reaction_id, int):
                    raise LedgerError("opposite command reaction has no stable ID")
                _retry(lambda reaction_id=reaction_id: api.request(
                    "DELETE", f"{endpoint}/{reaction_id}"))
                removed_opposite = True
        exists = any(
            item.get("content") == target and (item.get("user") or {}).get("login") == bot
            for item in reactions
        )
        if not exists:
            created = _retry(lambda: api.request("POST", endpoint, {"content": target}))
            if created.get("content") != target or (created.get("user") or {}).get("login") != bot:
                raise LedgerError("command completion reaction readback or App author mismatch")
            created_target = True
        else:
            created_target = False
        observed = _retry(lambda: api.request("GET", endpoint + "?per_page=100"))
        if not any(
            item.get("content") == target and (item.get("user") or {}).get("login") == bot
            for item in observed
        ) or any(
            item.get("content") == opposite and (item.get("user") or {}).get("login") == bot
            for item in observed
        ):
            raise LedgerError("terminal command reaction readback mismatch")
        status = "updated" if removed_opposite else "created" if created_target else "existing"
        results.append({"command_id": receipt["command_id"], "comment_id": comment_id, "status": status})
    return results
