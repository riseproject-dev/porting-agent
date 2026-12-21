#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Check that the lifecycle tables are consistent (``lifecycle.check_table``).

``uv run --locked python scripts/check-lifecycle.py`` prints every problem
and a summary of the tables, and exits 1 when there is a problem.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pipeline import lifecycle  # noqa: E402


def main() -> int:
    problems = lifecycle.check_table()
    for problem in problems:
        print(f"error: {problem}", file=sys.stderr)
    print(f"lifecycle table: {lifecycle.table_summary()}; "
          + (f"{len(problems)} problems" if problems else "consistent"))
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
