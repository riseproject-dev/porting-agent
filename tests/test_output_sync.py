# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The output of a step is written in one piece (``pipeline.output_sync``)."""

import contextlib
import io
import logging
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from pipeline import collect, output_sync
from pipeline import tick as tick_module
from pipeline.options import TickOptions


class OutputCase(unittest.TestCase):
    def setUp(self):
        stats = dict(collect.HTTP_STATS)
        self.addCleanup(collect.HTTP_STATS.update, stats)
        # stdout and stderr on one terminal.
        self.terminal = io.StringIO()
        for redirect in (contextlib.redirect_stdout, contextlib.redirect_stderr):
            manager = redirect(self.terminal)
            manager.__enter__()
            self.addCleanup(manager.__exit__, None, None, None)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.log = Path(self.tmp.name) / "tick.log"

        def detach():
            root = logging.getLogger("porting")
            for handler in list(root.handlers):
                if getattr(handler, "_porting", False):
                    root.removeHandler(handler)
                    handler.close()
            root.propagate = True
            root.setLevel(logging.NOTSET)
        self.addCleanup(detach)

    def lines(self):
        return self.terminal.getvalue().splitlines()


class TestGroups(OutputCase):
    def test_the_steps_of_two_threads_do_not_mix(self):
        """Each thread writes in turn to stdout, stderr and the log; each
        step comes out whole, on the terminal and in the log file."""
        turns = threading.Barrier(2, timeout=10)

        def work(name):
            with tick_module.step(name):
                for i in range(3):
                    turns.wait()
                    print(f"{name} out {i}")
                    print(f"{name} err {i}", file=sys.stderr)
                    tick_module.LOG.info("%s log %d", name, i)
                turns.wait()
        with output_sync.synchronized():
            tick_module.configure_logging(TickOptions(log=str(self.log)))
            threads = [threading.Thread(target=work, args=(n,)) for n in ("alpha", "beta")]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        lines = self.lines()
        self.assertEqual(len(lines), 2 * (2 + 3 * 3))
        for half in (lines[:11], lines[11:]):
            name = "alpha" if "alpha" in half[0] else "beta"
            self.assertTrue(all(name in line for line in half), half)
            self.assertIn(f"{name}: started", half[0])
            self.assertEqual(half[1:3], [f"{name} out 0", f"{name} err 0"])
            self.assertIn(f"{name} log 0", half[3])
            self.assertIn(f"{name}: done in", half[-1])
        logged = self.log.read_text().splitlines()
        self.assertEqual(logged, [line for line in lines if " INFO " in line])

    def test_nothing_is_written_before_the_step_ends(self):
        with output_sync.synchronized():
            with output_sync.grouped():
                print("a", flush=True)
                with output_sync.grouped():
                    print("b", file=sys.stderr)
                self.assertEqual(self.lines(), [])
            self.assertEqual(self.lines(), ["a", "b"])
            print("c")
            self.assertEqual(self.lines(), ["a", "b", "c"])

    def test_a_step_that_raises_is_written(self):
        with output_sync.synchronized(), self.assertRaises(KeyError), output_sync.grouped():
            print("before")
            raise KeyError("x")
        self.assertEqual(self.lines(), ["before"])

    def test_the_output_of_a_child_process_is_part_of_the_step(self):
        child = "import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)"
        with output_sync.synchronized(), output_sync.grouped():
            print("before")
            self.assertEqual(output_sync.run([sys.executable, "-c", child]).returncode, 3)
            with self.assertRaises(subprocess.CalledProcessError):
                output_sync.run([sys.executable, "-c", child], check=True)
            self.assertEqual(self.lines(), [])
        self.assertEqual(self.lines(), ["before", *["out", "err"] * 2])

    def test_the_streams_are_restored(self):
        before = sys.stdout, sys.stderr
        with output_sync.synchronized():
            self.assertIsInstance(sys.stdout, output_sync.Synced)
            self.assertIsInstance(sys.stderr, output_sync.Synced)
        self.assertEqual((sys.stdout, sys.stderr), before)


class TestTheTick(OutputCase):
    def test_the_error_of_an_issue_is_part_of_its_output(self):
        turns = threading.Barrier(2, timeout=10)

        def one(_t, number):
            turns.wait()
            print(f"issue {number}")
            turns.wait()
            raise RuntimeError(f"boom {number}")
        t = mock.Mock(dry_run=True, durable=False, policy={}, **{"numbers.return_value": [1, 2]})
        options = TickOptions(offline=True, report=str(Path(self.tmp.name) / "report.json"))
        with mock.patch("pipeline.tick.load", return_value=t), \
                mock.patch("pipeline.tick.load_policy", return_value={}), \
                mock.patch("pipeline.tick.decide.new_report", return_value={}), \
                mock.patch("pipeline.tick.publish_report"), \
                mock.patch("pipeline.tick.tick_issue", side_effect=one):
            self.assertEqual(tick_module.run(options), 1)
        text = self.terminal.getvalue()
        first, second = sorted((text.index("#1: started"), text.index("#2: started")))
        for part in (text[first:second], text[second:]):
            number, other = ("1", "2") if part.startswith("#1") else ("2", "1")
            self.assertIn(f"RuntimeError: boom {number}", part)
            self.assertIn(f"::error title=Issue {number}::", part)
            self.assertNotIn(f"boom {other}", part)


if __name__ == "__main__":
    unittest.main()
