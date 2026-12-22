# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""``python -m pipeline tick [options]``: one tick of the controller.

``python -m pipeline loop [--interval 1m] [options]``: one tick after
another, every interval (``pipeline.loop``).

``python -m pipeline migrate [--push] [--report FILE]``: run the pending
one-shot migrations and make their commit (``pipeline.migrate.command``);
``--pending`` prints whether one is pending.
"""

from __future__ import annotations

import argparse
from pathlib import Path

from pipeline import loop, migrate, options, tick
from pipeline.common import load_policy, repository_root


def _interval(text: str) -> float:
    try:
        return loop.interval(text)
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from None


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(prog="python -m pipeline")
    commands = top.add_subparsers(dest="command", required=True)
    one = commands.add_parser("tick", help="move every contribution one tick forward")
    options.add_tick_arguments(one)
    many = commands.add_parser("loop", help="run one tick after another, every interval")
    many.add_argument("--interval", type=_interval, default=60.0, metavar="30s|1m|1h",
                      help="the time from the start of one tick to the start of the next "
                           "(default 1m)")
    options.add_tick_arguments(many)
    shape = commands.add_parser("migrate", help="run the pending migrations of the state and "
                                                "commit what they changed")
    shape.add_argument("--root", help="the checkout of the control repository")
    shape.add_argument("--report", help="write the report of the migration to this file")
    shape.add_argument("--push", action="store_true",
                       help="push the migration commit to origin/main")
    shape.add_argument("--pending", action="store_true",
                       help="print true when a one-shot migration awaits, false otherwise")
    return top


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    if args.command == "migrate":
        root = Path(args.root) if args.root else repository_root()
        if args.pending:
            print(str(migrate.pending(root, {})).lower())
            return 0
        return migrate.command(root, load_policy(), report=args.report, push=args.push)
    if args.command == "loop":
        return loop.run(options.tick_options(args), args.interval)
    return tick.run(options.tick_options(args))


if __name__ == "__main__":
    raise SystemExit(main())
