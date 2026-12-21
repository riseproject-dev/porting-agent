#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Validate the committed state of a checkout (``state.validate_checkout``).

``uv run --locked python scripts/check-state.py [ROOT]`` validates every
state file under ``ROOT/.state`` (the repository by default) in the current
shape, as the pending one-shot migrations leave it, and exits 1 when a file
is invalid.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pipeline import state  # noqa: E402
from pipeline.common import load_policy, repository_root  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="scripts/check-state.py")
    parser.add_argument("root", nargs="?", help="the checkout to validate")
    args = parser.parse_args(argv)
    root = Path(args.root) if args.root else repository_root()
    return state.validate_checkout(root, load_policy())


if __name__ == "__main__":
    raise SystemExit(main())
