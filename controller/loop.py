# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""``python -m controller loop [--interval 1m] [tick options]``: one tick
after another.

The loop does nothing but call ``tick.run`` in this process, with the same
options every time, and wait ``--interval`` between the start of one tick
and the start of the next (at once when a tick took longer). Each tick loads
the state and the policy again. A tick that fails, or raises, is logged and
the loop goes on; Ctrl-C stops it.
"""

from __future__ import annotations

import logging
import re
import time
import traceback
from typing import Callable

from controller import tick
from controller.options import TickOptions

LOG = logging.getLogger("porting.controller.loop")
_INTERVAL = re.compile(r"([1-9][0-9]*)([smh])")
_UNIT = {"s": 1, "m": 60, "h": 3600}


def interval(text: str) -> float:
    """Seconds of an interval written ``30s``, ``1m`` or ``1h``."""
    match = _INTERVAL.fullmatch(text.strip())
    if not match:
        raise ValueError(f"an interval is a number and s, m or h (30s, 1m, 1h), not {text!r}")
    return int(match.group(1)) * _UNIT[match.group(2)]


def run(options: TickOptions, every: float, *, ticks: int | None = None,
        one: Callable[[TickOptions], int] = tick.run,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep) -> int:
    """Run ``one`` every ``every`` seconds, ``ticks`` times or forever.
    Returns 0 when Ctrl-C stops it, or after the last of ``ticks``."""
    done = 0
    try:
        while ticks is None or done < ticks:
            started = clock()
            try:
                code = one(options)
            except Exception as error:  # a failed tick never stops the loop
                LOG.error("tick %d raised %s: %s\n%s", done + 1, type(error).__name__, error,
                          traceback.format_exc())
            else:
                if code:
                    LOG.error("tick %d failed with exit code %d", done + 1, code)
            done += 1
            if ticks is not None and done >= ticks:
                break
            sleep(max(0.0, started + every - clock()))
    except KeyboardInterrupt:
        LOG.info("stopped after %d ticks", done)
    return 0
