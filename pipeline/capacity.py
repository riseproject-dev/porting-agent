# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Coarse failure classes of a sanitized CI or worker log excerpt.

Task admission never reads runner pressure: the planner and the worker run on
GitHub-hosted runners, and the riscv64 runner queue does not gate them.
"""

from __future__ import annotations

# ``gh act`` is an optional aid to the worker's reproduction: its failure
# never blocks an outcome whose direct build and test commands passed in the
# exact riscv64 image, so its class is advisory.
ADVISORY_FAILURE_CLASSES = frozenset({"act_unsupported"})


def blocks_outcome(failure_class: str) -> bool:
    """Whether a failure of this class may block an outcome."""
    return failure_class not in ADVISORY_FAILURE_CLASSES


def classify_failure(text: str) -> str:
    """Coarse failure class from a sanitized log excerpt. Unknown stays
    unknown and goes to bounded evidence collection or a human. Whether a
    class may block an outcome is ``blocks_outcome``."""
    t = text.lower()
    if any(s in t for s in ("manifest unknown", "no matching manifest", "image pull failed")):
        return "image_unavailable"
    if "qemu" in t and any(s in t for s in ("failed", "missing", "exec format error")):
        return "qemu"
    if any(s in t for s in ("gh act", "unsupported workflow command", "act does not support")):
        return "act_unsupported"
    if any(s in t for s in ("model gateway", "model infrastructure", "llm provider unavailable")):
        return "model_infrastructure"
    if any(s in t for s in ("waiting for a runner", "no runner", "runner lost communication",
                            "the operation was canceled", "econnreset", "503 service")):
        return "infrastructure"
    if any(s in t for s in ("resource not accessible by integration", "requires approval",
                            "403 forbidden", "permission denied (publickey)")):
        return "permission"
    if any(s in t for s in ("no matching distribution found", "could not find a version that satisfies")):
        return "dependency"
    if any(s in t for s in ("error:", "failed", "traceback", "assertionerror")):
        return "code"
    return "unknown"
