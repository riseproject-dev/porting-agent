# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The field reference of ``history.json`` in the reading-state skill is the
one the schemas generate, and names every field of the format."""

import importlib.util
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location("generate_history_doc",
                                              ROOT / "scripts/generate_history_doc.py")
doc = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(doc)


class TestHistoryReference(unittest.TestCase):
    def test_the_committed_skill_is_generated(self):
        self.assertEqual(doc.main(["--check"]), 0)

    def test_every_field_is_described(self):
        text = doc.reference()
        history = json.loads(doc.HISTORY.read_text())
        item = json.loads(doc.ITEM.read_text())
        for name in history["properties"]:
            self.assertIn(f"| `{name}` |", text)
        for name in item["$defs"]["fields"]["properties"]:
            self.assertIn(f"| `{name}` |", text)
        for name in history["$defs"]["entry"]["properties"]:
            self.assertIn(f"| `{name}` |", text)
        # No field of the reference lacks a description.
        for line in text.splitlines():
            if line.startswith("| `"):
                self.assertFalse(line.rstrip().endswith("|  |"), line)

    def test_the_skill_names_the_schema(self):
        skill = doc.SKILL.read_text()
        self.assertIn("`schemas/work_history.schema.json`", skill)
        self.assertNotIn("human_steering", skill)


if __name__ == "__main__":
    unittest.main()
