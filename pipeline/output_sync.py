# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The output of one step in one piece, as with ``make --output-sync=task``.

The threads of a run share its stdout, its stderr and its log file. While a
thread is in ``grouped``, what it writes to a ``Synced`` stream is kept, and
all of it is written when the group ends, in the order it was written, with
nothing of another thread in between. ``synchronized`` makes stdout and stderr
such streams.

A child process that inherits stdout or stderr writes past this: ``run`` starts
one whose output is written with that of the thread.
"""

from __future__ import annotations

import subprocess
import sys
import threading
from contextlib import contextmanager
from itertools import groupby
from typing import Any, TextIO

_LOCK = threading.Lock()
_THREAD = threading.local()


class Synced:
    """``stream``, written at once outside a group and at its end inside."""

    def __init__(self, stream: TextIO):
        self._stream = stream

    def write(self, text: str) -> int:
        kept = getattr(_THREAD, "kept", None)
        if kept is not None:
            kept.append((self._stream, text))
        else:
            with _LOCK:
                self._stream.write(text)
        return len(text)

    def writelines(self, lines) -> None:
        self.write("".join(lines))

    def flush(self) -> None:
        # What a group keeps is flushed when it ends.
        if getattr(_THREAD, "kept", None) is None:
            with _LOCK:
                self._stream.flush()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


@contextmanager
def grouped():
    """Write what this thread writes in the block in one piece when the block
    ends, also when it raises. A group inside another is part of it."""
    if getattr(_THREAD, "kept", None) is not None:
        yield
        return
    kept = _THREAD.kept = []
    try:
        yield
    finally:
        _THREAD.kept = None
        with _LOCK:
            for _, part in groupby(kept, key=lambda entry: id(entry[0])):
                entries = list(part)
                stream = entries[0][0]
                stream.write("".join(text for _, text in entries))
                # Before the next stream, so the order holds between them.
                stream.flush()


def run(command: list[str], *, check: bool = False,
        **options: Any) -> subprocess.CompletedProcess:
    """``subprocess.run``, with the output of the child written to the stdout
    and the stderr of this thread once it ends."""
    done = subprocess.run(command, capture_output=True, text=True, errors="replace", **options)
    sys.stdout.write(done.stdout)
    sys.stderr.write(done.stderr)
    if check:
        done.check_returncode()
    return done


@contextmanager
def synchronized():
    """Make stdout and stderr ``Synced`` streams in the block."""
    before = sys.stdout, sys.stderr
    sys.stdout, sys.stderr = Synced(before[0]), Synced(before[1])
    try:
        yield
    finally:
        sys.stdout, sys.stderr = before
