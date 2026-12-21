# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""``python -m controller tick``: one reconciliation tick."""

from __future__ import annotations

import sys

from controller import reconcile


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] != "tick":
        print("usage: python -m controller tick [options]", file=sys.stderr)
        return 2
    return reconcile.main(argv[1:])


if __name__ == "__main__":
    raise SystemExit(main())
