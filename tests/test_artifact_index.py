# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""One paginated listing of a repository's artifacts replaces a listing per
run, with a fake `gh` that serves the pages."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).parents[1]
FAKE_GH = """#!/bin/sh
echo "$2" >> "$GH_CALLS"
page=$(printf '%s' "$2" | sed -n 's/.*[?&]page=\\([0-9]*\\).*/\\1/p')
cat "$GH_PAGES/$page.json"
"""


def artifact(run: int, ident: int, expired: bool = False) -> dict:
    return {"id": ident, "expired": expired, "expires_at": "2026-12-30T00:00:00Z",
            "workflow_run": {"id": run}}


@unittest.skipUnless(shutil.which("jq"), "jq needed")
class TestArtifactIndex(unittest.TestCase):
    def run_index(self, pages: list[list[dict]]) -> tuple[list[str], list[str]]:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "bin").mkdir()
            gh = root / "bin/gh"
            gh.write_text(FAKE_GH)
            gh.chmod(0o755)
            for number, artifacts in enumerate(pages, start=1):
                (root / f"{number}.json").write_text(json.dumps({"artifacts": artifacts}))
            env = dict(os.environ, PATH=f"{root / 'bin'}:{os.environ['PATH']}",
                       GH_PAGES=str(root), GH_CALLS=str(root / "calls"),
                       GITHUB_REPOSITORY="o/r")
            result = subprocess.run([str(ROOT / "scripts/artifact_index.sh"), "porting-publication"],
                                    env=env, capture_output=True, text=True, check=True)
            calls = (root / "calls").read_text().split()
            return result.stdout.splitlines(), calls

    def test_one_call_lists_every_run_and_leaves_out_expired_artifacts(self):
        lines, calls = self.run_index([[artifact(11, 501), artifact(12, 502, expired=True),
                                        artifact(13, 503)]])
        self.assertEqual(lines, ["11 501 2026-12-30T00:00:00Z", "13 503 2026-12-30T00:00:00Z"])
        self.assertEqual(len(calls), 1)
        self.assertIn("name=porting-publication", calls[0])

    def test_a_full_page_asks_for_the_next_and_the_listing_is_bounded(self):
        full = [artifact(1000 + n, 9000 + n) for n in range(100)]
        lines, calls = self.run_index([full, [artifact(5, 77)]])
        self.assertEqual(len(lines), 101)
        self.assertEqual(len(calls), 2)
        lines, calls = self.run_index([full] * 7)
        self.assertEqual(len(calls), 5)


if __name__ == "__main__":
    unittest.main()
