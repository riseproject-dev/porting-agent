# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""``python -m controller tick [options]``: one tick of the controller.

``python -m controller loop [--interval 1m] [options]``: one tick after
another, every interval (``controller.loop``).
"""

from __future__ import annotations

import argparse

from controller import loop, options, tick


def _interval(text: str) -> float:
    try:
        return loop.interval(text)
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from None


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(prog="python -m controller")
    commands = top.add_subparsers(dest="command", required=True)
    one = commands.add_parser("tick", help="move every contribution one tick forward")
    options.add_tick_arguments(one)
    many = commands.add_parser("loop", help="run one tick after another, every interval")
    many.add_argument("--interval", type=_interval, default=60.0, metavar="30s|1m|1h",
                      help="the time from the start of one tick to the start of the next "
                           "(default 1m)")
    options.add_tick_arguments(many)
    return top


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    if args.command == "loop":
        return loop.run(options.tick_options(args), args.interval)
    return tick.run(options.tick_options(args))


if __name__ == "__main__":
    raise SystemExit(main())
