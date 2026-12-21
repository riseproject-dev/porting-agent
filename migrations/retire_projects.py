# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""One-shot migration: the project records leave the state.

A project record (``.state/projects/<owner>--<repo>.json``) listed the
contributions of an upstream and named the one that was active, for a limit
of one live contribution per upstream that no longer exists. Its other
fields were never filled, and no project was ever parked. Nothing reads them
now: intake reads a parked project from the contributions of its upstream.

This migration deletes every file of ``.state/projects`` and the directory.
Every contribution keeps its ``project_id``. Nothing is written to GitHub.
The migration job runs this file once and removes it in the commit that
publishes the deletion (``migrate``).
"""

from __future__ import annotations

from pathlib import Path

from pipeline.common import STATE_ROOT

KIND = "projects"


def migrate(root, policy, *, now, run=None) -> list[str]:
    directory = Path(root) / STATE_ROOT / KIND
    if not directory.is_dir():
        return []
    deleted = []
    for path in sorted(directory.glob("*.json")):
        path.unlink()
        deleted.append(f"{STATE_ROOT}/{KIND}/{path.name}")
    if not any(directory.iterdir()):
        directory.rmdir()
    return deleted
