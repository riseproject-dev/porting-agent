# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Dependency proposals cannot leave authored workflow pins unchanged."""

import json
import re
import shutil
import tempfile
import unittest
from pathlib import Path

from scripts.dependencies import sync

ROOT = Path(__file__).parents[1]


class TestDependencySynchronization(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        shutil.copytree(ROOT / "scripts/dependencies", self.root / "scripts/dependencies")
        (self.root / "scripts").mkdir(exist_ok=True)
        shutil.copy(ROOT / "scripts/install_gh_aw.sh", self.root / "scripts/install_gh_aw.sh")
        workflows = self.root / ".github/workflows"
        workflows.mkdir(parents=True)
        pins = json.loads((ROOT / "scripts/dependencies/package.json").read_text())["dependencies"]
        pi = pins["@earendil-works/pi-coding-agent"]
        for name in ("planner", "worker"):
            source = f'engine:\n  id: pi\n  version: "{pi}"\n'
            source += (
                f"  extensions:\n    - npm:pi-subagents@{pins['pi-subagents']}\n"
                "mcp-servers:\n  pi-web-access:\n"
                f'    args: ["-y", "pi-web-access@{pins["pi-web-access"]}"]\n'
            )
            (workflows / f"{name}.md").write_text(source)
            (workflows / f"{name}.lock.yml").write_text("generated\n")

    def tearDown(self):
        self.tmp.cleanup()

    def update(self, package: str, version: str) -> None:
        path = self.root / "scripts/dependencies/package.json"
        manifest = json.loads(path.read_text())
        manifest["dependencies"][package] = version
        path.write_text(json.dumps(manifest))

    def test_pins_match(self):
        self.assertEqual(sync.synchronize(self.root), [])

    def test_runtime_proposal_needs_source_sync(self):
        self.update("@earendil-works/pi-coding-agent", "1.99.0")
        self.update("pi-web-access", "0.99.0")
        self.assertEqual(len(sync.synchronize(self.root)), 2)
        self.assertEqual(sync.synchronize(self.root, write=True), [])
        self.assertEqual(sync.synchronize(self.root), [])
        source = (self.root / ".github/workflows/planner.md").read_text()
        self.assertIn('version: "1.99.0"', source)
        self.assertIn('args: ["-y", "pi-web-access@0.99.0"]', source)

    def test_prerelease_and_compiler_upgrade_do_not_silently_merge(self):
        self.update("pi-web-access", "0.99.0-beta.1")
        with self.assertRaises(ValueError):
            sync.synchronize(self.root)
        self.update("pi-web-access", "0.99.0")
        module = self.root / "scripts/dependencies/go.mod"
        module.write_text(
            re.sub(r"(github\.com/github/gh-aw )v\S+", r"\1v99.0.0", module.read_text())
        )
        errors = sync.synchronize(self.root, write=True)
        self.assertTrue(any("reviewed installer hashes" in error for error in errors))
