# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""``python -m controller loop``: one tick after another (``controller.loop``)."""

from __future__ import annotations

import contextlib
import io
import unittest
from unittest import mock

from controller import __main__ as cli
from controller import loop
from controller.options import TickOptions


class Clock:
    def __init__(self, tick_seconds=0.0):
        self.now = 0.0
        self.tick_seconds = tick_seconds
        self.sleeps: list[float] = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def tick(self, options):
        self.now += self.tick_seconds
        return 0


class TestInterval(unittest.TestCase):
    def test_seconds_minutes_and_hours(self):
        self.assertEqual([loop.interval(t) for t in ("30s", "1m", "1h", "90m")],
                         [30, 60, 3600, 5400])

    def test_anything_else_is_refused(self):
        for text in ("", "0m", "1", "1d", "-1m", "1.5m", "m"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                loop.interval(text)


class TestLoop(unittest.TestCase):
    def test_each_tick_starts_one_interval_after_the_one_before(self):
        clock = Clock(tick_seconds=20)
        calls = []
        options = TickOptions(dry_run=True)
        code = loop.run(options, 60, ticks=3, one=lambda o: calls.append(o) or clock.tick(o),
                        clock=clock, sleep=clock.sleep)
        self.assertEqual(code, 0)
        self.assertEqual(calls, [options] * 3)
        self.assertEqual(clock.sleeps, [40, 40])

    def test_a_tick_longer_than_the_interval_is_followed_at_once(self):
        clock = Clock(tick_seconds=90)
        loop.run(TickOptions(), 60, ticks=2, one=clock.tick, clock=clock, sleep=clock.sleep)
        self.assertEqual(clock.sleeps, [0.0])

    def test_a_failed_tick_does_not_stop_the_loop(self):
        clock = Clock()
        results = iter([RuntimeError("boom"), 1, 0])

        def one(options):
            value = next(results)
            if isinstance(value, Exception):
                raise value
            return value
        with self.assertLogs("porting.controller.loop", "ERROR") as logs:
            self.assertEqual(loop.run(TickOptions(), 1, ticks=3, one=one, clock=clock,
                                      sleep=clock.sleep), 0)
        self.assertEqual(len(logs.records), 2)
        self.assertIn("RuntimeError: boom", logs.output[0])
        self.assertIn("exit code 1", logs.output[1])

    def test_ctrl_c_stops_the_loop(self):
        clock = Clock()

        def sleep(seconds):
            raise KeyboardInterrupt
        calls = []
        self.assertEqual(loop.run(TickOptions(), 60, one=lambda o: calls.append(o) or 0,
                                  clock=clock, sleep=sleep), 0)
        self.assertEqual(len(calls), 1)


class TestCommandLine(unittest.TestCase):
    def test_loop_passes_the_tick_options_and_the_interval(self):
        with mock.patch("controller.loop.run", return_value=0) as run:
            self.assertEqual(cli.main(["loop", "--interval", "30s", "--dry-run", "--push",
                                       "--http-cache", "/tmp/c.sqlite"]), 0)
        options, every = run.call_args.args
        self.assertEqual(every, 30)
        self.assertTrue(options.dry_run and options.push)
        self.assertEqual(options.http_cache, "/tmp/c.sqlite")
        with mock.patch("controller.loop.run", return_value=0) as run:
            cli.main(["loop"])
        self.assertEqual(run.call_args.args[1], 60)

    def test_a_bad_interval_is_a_usage_error(self):
        with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
            cli.main(["loop", "--interval", "5d"])
        self.assertIn("30s, 1m, 1h", err.getvalue())

    def test_tick_still_runs_one_tick(self):
        with mock.patch("controller.tick.run", return_value=0) as run:
            self.assertEqual(cli.main(["tick", "--offline"]), 0)
        self.assertTrue(run.call_args.args[0].offline)


if __name__ == "__main__":
    unittest.main()
