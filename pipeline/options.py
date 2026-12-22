# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The options of ``python -m pipeline tick`` and ``loop``."""

from __future__ import annotations

import argparse
from dataclasses import dataclass


@dataclass
class TickOptions:
    # The checkout of the control repository; the repository root by default.
    root: str | None = None
    # Where the report of the tick is written; printed when unset.
    report: str | None = None
    # The directory the Results of the planner and worker runs are
    # collected into; a scratch directory when unset.
    publications: str | None = None
    # Command comments are read from this time on.
    since: str | None = None
    # Read nothing from GitHub and make no effect.
    offline: bool = False
    # A human launched the run: every hold for a failure of the pipeline is
    # released once.
    manual: bool = False
    # Every write is logged and not sent, and the state is not written.
    dry_run: bool = False
    # Push the state commit of the tick to origin/main, rebased on its tip
    # when main moved, and move the checkout to what landed (the workflow
    # passes it).
    push: bool = False
    # The SQLite file of the HTTP cache of the reads; uncached when unset.
    http_cache: str | None = None
    # A file the log is written to, beside stderr.
    log: str | None = None
    verbose: bool = False


def add_tick_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--root", help="the checkout of the control repository")
    parser.add_argument("--report", help="write the report of the tick to this file")
    parser.add_argument("--publications", metavar="DIR",
                        help="collect the planner and worker Results into this directory")
    parser.add_argument("--since", help="read command comments from this time on")
    parser.add_argument("--offline", action="store_true",
                        help="read nothing from GitHub and make no effect")
    parser.add_argument("--manual", action="store_true",
                        help="a human launched the controller: every hold for a failure of "
                             "the pipeline is released once")
    parser.add_argument("--dry-run", action="store_true",
                        help="log every write instead of sending it, and write no state")
    parser.add_argument("--push", action="store_true",
                        help="push the state commit of the tick to origin/main")
    parser.add_argument("--http-cache", metavar="PATH",
                        help="the SQLite file of the HTTP cache of the reads")
    parser.add_argument("--log", metavar="FILE", help="also write the log to this file")
    parser.add_argument("-v", "--verbose", action="store_true", help="log every read too")


def tick_options(args: argparse.Namespace) -> TickOptions:
    return TickOptions(**{name: getattr(args, name) for name in TickOptions.__dataclass_fields__})
