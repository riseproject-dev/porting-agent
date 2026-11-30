# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The fork a writer workflow serializes on, and the check of its input."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import fork_writer
from common import contribution_file_id
from tests.helpers import contribution

OP = "op-" + "a" * 24


class TestForkWriter(unittest.TestCase):
    def write(self, root: Path, record: dict, target: str) -> None:
        (root / ".state/operations").mkdir(parents=True)
        (root / ".state/contributions").mkdir(parents=True)
        (root / ".state/operations" / f"{OP}.json").write_text(json.dumps(
            {"operation_id": OP, "contribution_id": record["contribution_id"],
             "target": {"repository": target}}))
        (root / ".state/contributions" / f"{contribution_file_id(record['contribution_id'])}.json"
         ).write_text(json.dumps(record))

    def test_the_recorded_fork_names_the_group_else_the_operation_target(self):
        record = contribution()
        self.assertEqual(fork_writer.fork_of(record), record["fork"]["name"])
        record["fork"] = None
        self.assertEqual(fork_writer.fork_of(record), fork_writer.NONE)
        self.assertEqual(fork_writer.fork_of(record, {"target": {"repository": "o/f"}}), "o/f")

    def test_the_input_must_be_the_fork_of_the_operation(self):
        record = contribution()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write(root, record, record["fork"]["name"])
            self.assertEqual(fork_writer.operation_fork(root, OP), record["fork"]["name"])
            fork_writer.check(record["fork"]["name"], record["fork"]["name"])
            with self.assertRaises(fork_writer.ForkMismatch):
                fork_writer.check("riseproject-upstreaming/other", record["fork"]["name"])
            with self.assertRaises(fork_writer.ForkMismatch):
                fork_writer.check("../x", "../x")
            with self.assertRaises(fork_writer.ForkMismatch):
                fork_writer.operation_fork(root, "../op")

    def test_the_commands_exit_non_zero_for_another_fork(self):
        record = contribution()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write(root, record, record["fork"]["name"])
            path = root / "record.json"
            path.write_text(json.dumps(record))
            fork = record["fork"]["name"]
            self.assertEqual(fork_writer.main(["record", "--record", str(path), "--fork", fork]), 0)
            self.assertEqual(fork_writer.main(["record", "--record", str(path), "--fork", "a/b"]), 1)
            self.assertEqual(fork_writer.main(["record", "--record", str(path), "--fork", "-"]), 1)
            record["fork"] = None
            path.write_text(json.dumps(record))
            self.assertEqual(fork_writer.main(["record", "--record", str(path), "--fork", "-"]), 0)


if __name__ == "__main__":
    unittest.main()
