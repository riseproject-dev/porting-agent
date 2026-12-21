# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""``python -m controller tick [options]``: one tick of the controller."""

from __future__ import annotations

import argparse

from controller import options, tick


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(prog="python -m controller")
    commands = top.add_subparsers(dest="command", required=True)
    one = commands.add_parser("tick", help="move every contribution one tick forward")
    options.add_tick_arguments(one)
    return top


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    return tick.run(options.tick_options(args))


if __name__ == "__main__":
    raise SystemExit(main())
