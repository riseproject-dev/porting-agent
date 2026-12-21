# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""What a tick tells: the report, the workflow annotations, and the step
summary of the Actions run."""

from __future__ import annotations

import json
import os
from pathlib import Path

from pipeline import isolation

# Bound of one workflow annotation.
MAX_ANNOTATION = 600


def processing_error_annotations(report: dict) -> list[str]:
    """One GitHub Actions ``::error::`` line per processing error of a tick.

    The text is built from the bounded description in the report, cleaned
    again, and escaped as the workflow command format requires, so a message
    can neither span lines nor start another command."""
    lines = []
    for item in report.get("processing_errors") or []:
        text = isolation.clean_text(
            f"processing error for {item.get('contribution')} in {item.get('step')}: "
            f"{item.get('error_class')}: {item.get('message')}; {item.get('decision')}",
            MAX_ANNOTATION)
        text = text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
        lines.append(f"::error::{text}")
    return lines


def held_annotations(report: dict) -> list[str]:
    """One ``::warning::`` line per task held for a failure of the pipeline."""
    lines = []
    for item in report.get("task_recovery") or []:
        if item.get("held"):
            text = isolation.clean_text(f"{item.get('contribution')}: {item.get('alert')}",
                                        MAX_ANNOTATION)
            text = text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
            lines.append(f"::warning title=Held for a failure of the pipeline::{text}")
    return lines


def write(report: dict, path: str | None) -> str:
    """Write the report to ``path``, or return it to be printed."""
    text = json.dumps(report, indent=2, default=str)
    if path:
        Path(path).write_text(text)
    return text


def step_summary(report: dict, environ=os.environ) -> None:
    """Append the report to the step summary of the Actions run, when there
    is one."""
    target = environ.get("GITHUB_STEP_SUMMARY")
    if not target:
        return
    with open(target, "a", encoding="utf-8") as summary:
        summary.write("## Porting reconciliation\n```json\n")
        summary.write(json.dumps(report, indent=2, default=str))
        summary.write("\n```\n")
