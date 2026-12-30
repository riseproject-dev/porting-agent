# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The collection of the planner and worker Results of a tracking issue
(``pipeline.inventory``), against a fake GitHub."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from pipeline import collect, inventory
from pipeline import tick as tick_module

NOW = datetime(2026, 11, 23, 9, 0, tzinfo=timezone.utc)


def bundle(files: dict[str, str]) -> bytes:
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        for name, text in files.items():
            archive.writestr(name, text)
    return data.getvalue()


def artifact(run: int, ident: int, expired: bool = False) -> dict:
    return {"id": ident, "name": "porting-publication", "expired": expired,
            "expires_at": "2026-12-30T00:00:00Z", "workflow_run": {"id": run}}


def run(ident: int, status: str = "completed", ended: str = "2026-11-23T07:00:00Z") -> dict:
    return {"id": str(ident), "status": status, "updated_at": ended}


WORKER = {"outcome.json": json.dumps({"status": "published"}),
          "task.json": json.dumps({"task": "development_repair"})}


class Api:
    """The artifacts of each run, and their archives."""

    def __init__(self, *, artifacts=(), zips=None, fail=()):
        self.artifacts, self.zips, self.fail = list(artifacts), zips or {}, set(fail)
        self.calls: list[str] = []

    def paginate(self, path, *, key, max_pages):
        self.calls.append(path)
        ident = int(path.split("/actions/runs/")[1].split("/")[0])
        if ident in self.fail:
            raise collect.CollectError(f"GET {path}: HTTP 502", status=502)
        return [a for a in self.artifacts if a["workflow_run"]["id"] == ident]

    def get_bytes(self, path, *, max_bytes):
        self.calls.append(path)
        ident = int(path.split("/artifacts/")[1].split("/")[0])
        if ident not in self.zips:
            raise collect.CollectError(f"GET {path}: HTTP 410", status=410)
        return self.zips[ident]


class CollectionCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name) / "publications"

    def collect(self, api, *runs, processed=()):
        return inventory.collect_publications(api, self.dir, list(runs), set(processed), NOW)

    def read(self, name):
        path = self.dir / name
        return path.read_text().split("\n")[:-1] if path.exists() else None


class TestCollection(CollectionCase):
    def test_a_worker_artifact_is_collected_and_its_worker_run_id_dropped(self):
        """A `worker-run-id` file in a planner or worker artifact is deleted,
        so the Result is the Result of the run that uploaded it."""
        api = Api(artifacts=[artifact(11, 99)],
                  zips={99: bundle(dict(WORKER, **{"worker-run-id": "4242",
                                                   "dir/../../escape.json": "{}"}))})
        # Settled only once a record holds it.
        self.assertEqual(self.collect(api, run(11)), set())
        self.assertTrue((self.dir / "11/outcome.json").exists())
        self.assertFalse((self.dir / "11/worker-run-id").exists())
        # No path of the archive leaves the directory.
        self.assertTrue((self.dir / "11/escape.json").exists())
        self.assertFalse((Path(self.tmp.name) / "escape.json").exists())
        self.assertIsNone(self.read(".uncollected"))
        self.assertEqual((self.dir / "11/artifact-id").read_text(), "99")
        self.assertEqual((self.dir / "11/artifact-expires-at").read_text(),
                         "2026-12-30T00:00:00Z")
        [outcome] = tick_module._publication_outcomes(str(self.dir))
        self.assertEqual((outcome["worker_run_id"], outcome["publication_artifact_id"]),
                         ("11", 99))

    def test_an_artifact_the_record_holds_is_not_downloaded_and_its_run_is_settled(self):
        api = Api(artifacts=[artifact(11, 99)])
        self.assertEqual(self.collect(api, run(11), processed=[99]), {"11"})
        self.assertEqual(self.read(".processed"), ["11 99"])
        self.assertFalse(any("/zip" in call for call in api.calls))
        self.assertEqual(tick_module.processed_runs(str(self.dir)), frozenset({"11"}))

    def test_what_cannot_be_collected_is_named(self):
        api = Api(artifacts=[artifact(11, 98), artifact(11, 99), artifact(12, 100),
                             artifact(13, 101)],
                  zips={101: bundle({"task.json": json.dumps({"task": "development_patch"})})})
        self.assertEqual(self.collect(api, run(11), run(12), run(13)), {"11"})
        self.assertEqual(self.read(".uncollected"),
                         ["11 ambiguous", "12 download_failed", "13 rejected"])
        self.assertFalse((self.dir / "12").exists())
        self.assertFalse((self.dir / "13").exists())
        self.assertEqual(tick_module.uncollected_runs(str(self.dir)),
                         {"11": "ambiguous", "12": "download_failed", "13": "rejected"})

    def test_a_run_without_an_artifact_is_settled_once_none_can_be_listed_late(self):
        recent = NOW.isoformat()
        api = Api(artifacts=[artifact(14, 99, expired=True)])
        self.assertEqual(self.collect(api, run(11), run(12, ended=recent),
                                      run(13, status="in_progress"), run(14)), {"11", "14"})
        self.assertIsNone(self.read(".uncollected"))

    def test_a_failed_listing_settles_nothing(self):
        api = Api(artifacts=[artifact(11, 99)], zips={99: bundle(WORKER)}, fail={12})
        self.assertEqual(self.collect(api, run(12), run(11)), set())
        self.assertTrue((self.dir / "11").exists())

    def test_a_planning_artifact_without_its_outcome_is_recovered_or_rejected(self):
        api = Api(artifacts=[artifact(11, 99)],
                  zips={99: bundle({"task.json": json.dumps({"task": "planning"}),
                                    "result.json": "{}", "proposal.json": "{}",
                                    "plan.json": "{}"})})
        self.collect(api, run(11))
        # The trusted recovery refuses a Result that does not match the run.
        self.assertEqual(self.read(".uncollected"), ["11 rejected"])


if __name__ == "__main__":
    unittest.main()
