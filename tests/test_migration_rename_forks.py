# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The one-shot migration ``migrations/rename_forks.py``: a record that names
its fork by the legacy name is rewritten to the default name once GitHub
answers there with the same repository."""
import json
import tempfile
import unittest
from pathlib import Path

from pipeline import collect, engine, migrate, state
from pipeline.common import canonical_json
from tests.helpers import contribution, policy

ROOT = Path(__file__).resolve().parents[1]
migration = migrate.load(ROOT, "migrations/rename_forks.py")
OPEN = policy(read_only=False)
LATER = "2026-12-22T12:00:00+00:00"


class Api:
    def __init__(self, repos):
        self.repos = repos

    def get(self, path):
        name = path.removeprefix("/repos/")
        if name not in self.repos:
            raise collect.CollectError("HTTP 404")
        return self.repos[name]


def legacy(**fork):
    rec = contribution(phase="development", activity="waiting_ci")
    up = rec["upstream"]["full_name"]
    rec["fork"] = dict(rec["fork"], name=f"riseproject-upstreaming/{up.split('/', 1)[1]}",
                       repository_id=77, **fork)
    return rec


class TestRenameForks(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, record):
        rel = state.record_path("contributions", record)
        (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
        (self.root / rel).write_text(canonical_json(record), encoding="utf-8")
        return rel

    def read(self, rel):
        return json.loads((self.root / rel).read_text(encoding="utf-8"))

    def default(self, record):
        owner, repo = record["upstream"]["full_name"].split("/", 1)
        return f"riseproject-upstreaming/{owner}--{repo}"

    def test_a_renamed_fork_is_recorded_under_its_new_name(self):
        record = legacy()
        path = self.write(record)
        new_name = self.default(record)
        api = Api({new_name: {"id": 77, "full_name": new_name}})
        written = migration.migrate(self.root, OPEN, now=LATER, api=api)
        self.assertEqual(len(written), 2)
        new = self.read(path)
        self.assertEqual(new["fork"]["name"], new_name)
        self.assertEqual(engine.state_key(new), engine.state_key(record))
        self.assertEqual(new["revision"], record["revision"])
        event = self.read(written[1])
        self.assertEqual((event["kind"], event["cause"]["type"]), (migration.KIND, "migration"))
        self.assertEqual(event["details"]["to_fork"], new_name)

    def test_a_fork_not_renamed_is_kept(self):
        self.write(legacy())
        self.assertEqual(migration.migrate(self.root, OPEN, now=LATER, api=Api({})), [])

    def test_another_repository_at_the_new_name_is_not_taken(self):
        record = legacy()
        self.write(record)
        new_name = self.default(record)
        api = Api({new_name: {"id": 78, "full_name": new_name}})
        self.assertEqual(migration.migrate(self.root, OPEN, now=LATER, api=api), [])

    def test_a_fork_at_the_default_name_is_not_written(self):
        record = legacy()
        record["fork"]["name"] = self.default(record)
        self.write(record)
        self.assertEqual(migration.migrate(self.root, OPEN, now=LATER, api=Api({})), [])

    def test_offline_rewrites_without_reading(self):
        record = legacy()
        path = self.write(record)
        self.assertEqual(len(migration.migrate(self.root, OPEN, now=LATER, api=None)), 2)
        self.assertEqual(self.read(path)["fork"]["name"], self.default(record))


if __name__ == "__main__":
    unittest.main()
