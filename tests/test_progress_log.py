# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The log of a tick names each step and its reads, so a long run of reads
or of computation never leaves it silent."""

import unittest
from unittest import mock

from pipeline import collect


class TestStep(unittest.TestCase):
    def setUp(self):
        stats = dict(collect.HTTP_STATS)
        self.addCleanup(collect.HTTP_STATS.update, stats)

    def test_a_step_logs_its_start_and_its_end_with_its_reads(self):
        with self.assertLogs("porting.github", "INFO") as logs:
            with collect.step("read things"):
                collect.HTTP_STATS["requests"] += 3
                collect.HTTP_STATS["revalidated"] += 1
        self.assertEqual(logs.output[0], "INFO:porting.github:read things: started")
        self.assertRegex(logs.output[1],
                         r"read things: done in \d+\.\ds, 3 reads \(1 revalidated\)$")

    def test_a_step_that_raises_logs_that_it_failed(self):
        with self.assertLogs("porting.github", "INFO") as logs, self.assertRaises(KeyError):
            with collect.step("read things"):
                raise KeyError("x")
        self.assertIn("read things: failed in", logs.output[-1])


class TestHeartbeat(unittest.TestCase):
    def test_a_read_is_logged_once_the_heartbeat_elapsed(self):
        clock = iter([100.0, 100.0 + collect.HEARTBEAT_SECONDS, 101.0 + collect.HEARTBEAT_SECONDS])
        with mock.patch.object(collect.time, "monotonic", lambda: next(clock)), \
                mock.patch.object(collect, "_LAST_PROGRESS", [100.0]):
            with self.assertLogs("porting.github", "INFO") as logs:
                collect._heartbeat("https://api.github.com/a")  # at 100: too soon
                collect._heartbeat("https://api.github.com/b")  # 30s later: logged
                collect._heartbeat("https://api.github.com/c")  # 1s after b: too soon
                collect.LOG.info("end")
        self.assertEqual(len(logs.output), 2)
        self.assertIn("GET https://api.github.com/b (", logs.output[0])


if __name__ == "__main__":
    unittest.main()
