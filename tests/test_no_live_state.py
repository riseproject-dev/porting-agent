# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""No test reads the repository's live `.state`.

The controller commits to `.state` on every tick, so a test that reads it
breaks when the records move on. A test freezes the records it needs under
`tests/fixtures/` (the live ledger at 9d13725, the branch records) or builds
them in a temporary directory.
"""

import re
import unittest
from pathlib import Path

TESTS = Path(__file__).parent

# Source that reaches the live `.state` of the checkout: a path built from the
# repository root (or from this file's parents), a `.state` path literal, or
# the store opened on the repository root.
LIVE = (
    re.compile(r"\b(?:self\.)?(?:ROOT|REPO_ROOT|REPO)\b[^\n#]*[\"']\.state"),
    re.compile(r"parents\[\d\][^\n#]*[\"']\.state"),
    re.compile(r"\bPath\(\s*[\"']\.state"),
    re.compile(r"StateStore\(\s*(?:self\.)?(?:ROOT|REPO_ROOT|REPO|repository_root\(\))"),
    re.compile(r"load_all\(\s*\)"),
)
# `scripts/` and the repository layout name `.state` as a path they check
# for; `test_artifact` patches `repository_root`, with a frozen control copy;
# `test_spent_migrations` proves on the ledger itself that no standing
# migration selects a record.
ALLOWED = {"test_repository_contract.py", "test_no_live_state.py", "test_artifact.py",
           "test_spent_migrations.py"}


class TestNoLiveState(unittest.TestCase):
    def test_no_test_opens_the_live_state_of_the_repository(self):
        found = []
        for path in sorted(TESTS.glob("test_*.py")):
            if path.name in ALLOWED:
                continue
            for number, line in enumerate(path.read_text().splitlines(), start=1):
                if any(pattern.search(line) for pattern in LIVE):
                    found.append(f"{path.name}:{number}: {line.strip()}")
        self.assertEqual(found, [], "freeze the records under tests/fixtures/ instead")

    def test_the_guard_recognizes_the_reads_it_forbids(self):
        for line in ('(ROOT / ".state/events").glob("*")',
                     'json.loads((self.ROOT / ".state/contributions" / name).read_text())',
                     'root = Path(__file__).resolve().parents[1] / ".state"',
                     'Path(".state/events")',
                     'state.StateStore(ROOT, policy)'):
            self.assertTrue(any(pattern.search(line) for pattern in LIVE), line)
        for line in ('(self.root / ".state/events")', 'Path(directory) / ".state" / "evidence"'):
            self.assertFalse(any(pattern.search(line) for pattern in LIVE), line)


if __name__ == "__main__":
    unittest.main()
