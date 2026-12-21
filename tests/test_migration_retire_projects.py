# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The one-shot migration that deletes the project records."""

from __future__ import annotations

import importlib
import tempfile
import unittest
from pathlib import Path

from pipeline import state
from tests.helpers import policy

migration = importlib.import_module("migrations.retire_projects")


class TestRetireProjects(unittest.TestCase):
    def test_every_project_record_is_deleted_with_its_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            projects = root / ".state/projects"
            projects.mkdir(parents=True)
            for name in ("b--b.json", "a--a.json"):
                (projects / name).write_text("{}\n")
            written = migration.migrate(root, policy(), now="2026-12-21T00:00:00+00:00")
            self.assertEqual(written, [".state/projects/a--a.json", ".state/projects/b--b.json"])
            self.assertTrue(all(state.retired_path(path) for path in written))
            self.assertFalse(projects.exists())
            # Run again, it finds nothing to delete.
            self.assertEqual(migration.migrate(root, policy(), now="x"), [])


if __name__ == "__main__":
    unittest.main()
