# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The collection of the planner and worker Results of a tick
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
from pipeline.common import CONTROL_REPO

NOW = datetime(2026, 11, 23, 9, 0, tzinfo=timezone.utc)
REPO = {"full_name": CONTROL_REPO}


def bundle(files: dict[str, str]) -> bytes:
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        for name, text in files.items():
            archive.writestr(name, text)
    return data.getvalue()


def artifact(run: int, ident: int, expired: bool = False) -> dict:
    return {"id": ident, "expired": expired, "expires_at": "2026-12-30T00:00:00Z",
            "workflow_run": {"id": run}}


WORKER = {"outcome.json": json.dumps({"status": "published"}),
          "task.json": json.dumps({"task": "development_repair"})}


class Api:
    """The reads the collection makes, from tables; a key that is missing
    fails the read."""

    def __init__(self, *, artifacts=(), runs=None, run_reads=None, zips=None, fail=()):
        self.pages = [list(artifacts)[i:i + 100] for i in range(0, max(len(artifacts), 1), 100)]
        self.runs = runs or {}
        self.run_reads = run_reads or {}
        self.zips = zips or {}
        self.fail = set(fail)
        self.calls: list[str] = []

    def get(self, path):
        self.calls.append(path)
        for marker in self.fail:
            if marker in path:
                raise collect.CollectError(f"GET {path}: HTTP 502", status=502)
        if "/actions/artifacts?name=" in path:
            page = int(path.rsplit("page=", 1)[1])
            return {"artifacts": self.pages[page - 1] if page <= len(self.pages) else []}
        if "/actions/workflows/" in path:
            workflow = path.split("/actions/workflows/")[1].split("/")[0]
            return {"workflow_runs": [{"id": run} for run in self.runs.get(workflow, [])]}
        if "/actions/runs/" in path:
            run = path.rsplit("/", 1)[1]
            if run not in self.run_reads:
                raise collect.CollectError(f"GET {path}: HTTP 404", status=404)
            return self.run_reads[run]
        raise AssertionError(path)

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

    def collect(self, api, records=()):
        inventory.collect_publications(api, self.dir, records, now=NOW)

    def read(self, name):
        path = self.dir / name
        return path.read_text().split("\n")[:-1] if path.exists() else None


class TestTheIndex(unittest.TestCase):
    def test_one_listing_names_every_run_and_leaves_out_expired_artifacts(self):
        api = Api(artifacts=[artifact(11, 501), artifact(12, 502, expired=True),
                             artifact(13, 503)])
        self.assertEqual(inventory.artifact_index(api),
                         [("11", "501", "2026-12-30T00:00:00Z"),
                          ("13", "503", "2026-12-30T00:00:00Z")])
        self.assertEqual(len(api.calls), 1)
        self.assertIn("name=porting-publication", api.calls[0])

    def test_a_full_page_asks_for_the_next_and_the_listing_is_bounded(self):
        api = Api(artifacts=[artifact(1000 + n, 9000 + n) for n in range(101)])
        self.assertEqual(len(inventory.artifact_index(api)), 101)
        self.assertEqual(len(api.calls), 2)
        api = Api(artifacts=[artifact(1000 + n, 9000 + n) for n in range(700)])
        inventory.artifact_index(api)
        self.assertEqual(len(api.calls), inventory.INDEX_PAGES)


class TestCollection(CollectionCase):
    def test_a_worker_artifact_is_collected_and_its_worker_run_id_dropped(self):
        """A `worker-run-id` file in a planner or worker artifact is deleted,
        so the Result is the Result of the run that uploaded it."""
        api = Api(artifacts=[artifact(11, 99)], runs={"worker.lock.yml": [11]},
                  zips={99: bundle(dict(WORKER, **{"worker-run-id": "4242",
                                                   "dir/../../escape.json": "{}"}))})
        self.collect(api)
        self.assertTrue((self.dir / "11/outcome.json").exists())
        self.assertFalse((self.dir / "11/worker-run-id").exists())
        # No path of the archive leaves the directory.
        self.assertTrue((self.dir / "11/escape.json").exists())
        self.assertFalse((Path(self.tmp.name) / "escape.json").exists())
        self.assertEqual(self.read(".inventory"), ["11"])
        self.assertEqual(self.read(".listed-at"), ["2026-11-23T09:00:00Z"])
        self.assertIsNone(self.read(".uncollected"))
        self.assertEqual((self.dir / "11/artifact-id").read_text(), "99")
        self.assertEqual((self.dir / "11/artifact-expires-at").read_text(),
                         "2026-12-30T00:00:00Z")
        [outcome] = tick_module._publication_outcomes(str(self.dir))
        self.assertEqual((outcome["worker_run_id"], outcome["publication_artifact_id"]),
                         ("11", 99))

    def test_an_artifact_a_record_holds_is_not_downloaded(self):
        api = Api(artifacts=[artifact(11, 99)], runs={"worker.lock.yml": [11]})
        self.collect(api, [{"processed_results": [99]}])
        self.assertEqual(self.read(".processed"), ["11 99"])
        self.assertEqual(self.read(".inventory"), ["11"])
        self.assertFalse(any("/zip" in call for call in api.calls))
        self.assertEqual(tick_module.processed_runs(str(self.dir)), frozenset({"11"}))

    def test_what_cannot_be_collected_is_named(self):
        api = Api(artifacts=[artifact(11, 98), artifact(11, 99), artifact(12, 100),
                             artifact(13, 101)],
                  runs={"worker.lock.yml": [11, 12, 13]},
                  zips={101: bundle({"task.json": json.dumps({"task": "development_patch"})})})
        self.collect(api)
        self.assertEqual(self.read(".uncollected"),
                         ["11 ambiguous", "12 download_failed", "13 rejected"])
        self.assertFalse((self.dir / "12").exists())
        self.assertFalse((self.dir / "13").exists())
        self.assertEqual(tick_module.publication_collection(str(self.dir))[0],
                         {"11": "ambiguous", "12": "download_failed", "13": "rejected"})

    def test_an_indexed_run_no_listing_holds_is_read_directly(self):
        api = Api(artifacts=[artifact(11, 99), artifact(12, 98), artifact(13, 97)],
                  runs={},
                  run_reads={
                      "11": {"id": 11, "repository": REPO, "head_repository": REPO,
                             "path": ".github/workflows/planner.lock.yml", "status": "completed"},
                      # A run of a fork is left out.
                      "12": {"id": 12, "repository": REPO,
                             "head_repository": {"full_name": "someone/fork"},
                             "path": ".github/workflows/worker.lock.yml"},
                      # A run of another workflow is not a Result.
                      "13": {"id": 13, "repository": REPO, "head_repository": REPO,
                             "path": ".github/workflows/image.yml"}},
                  zips={99: bundle({"outcome.json": "{}",
                                    "task.json": json.dumps({"task": "planning"})})})
        self.collect(api)
        self.assertEqual(self.read(".inventory"), ["11"])
        self.assertTrue((self.dir / "11/outcome.json").exists())

    def test_the_direct_reads_are_bounded_and_newest_first(self):
        index = [artifact(100 + n, 500 + n) for n in range(30)]
        found, complete = inventory.indexed_runs(
            Api(run_reads={}), [(str(a["workflow_run"]["id"]), str(a["id"]), "")
                                for a in index], set())
        self.assertEqual(found, [])
        self.assertFalse(complete)
        api = Api(run_reads={})
        inventory.indexed_runs(api, [(str(a["workflow_run"]["id"]), str(a["id"]), "")
                                     for a in index], {"129"})
        self.assertEqual(len(api.calls), inventory.MAX_RUN_READS)
        self.assertTrue(api.calls[0].endswith("/runs/128"))

    def test_an_inventory_missing_a_listing_is_not_written(self):
        for failing in ("planner.lock.yml/runs", "/actions/artifacts?name="):
            with self.subTest(failing=failing):
                api = Api(artifacts=[artifact(11, 99)], runs={"worker.lock.yml": [11]},
                          zips={99: bundle(WORKER)}, fail={failing})
                self.collect(api)
                self.assertIsNone(self.read(".inventory"))
                self.assertIsNone(self.read(".listed-at"))

    def test_a_planning_artifact_without_its_outcome_is_recovered_or_rejected(self):
        api = Api(artifacts=[artifact(11, 99)], runs={"planner.lock.yml": [11]},
                  zips={99: bundle({"task.json": json.dumps({"task": "planning"}),
                                    "result.json": "{}", "proposal.json": "{}",
                                    "plan.json": "{}"})})
        self.collect(api)
        # The trusted recovery refuses a Result that does not match the run.
        self.assertEqual(self.read(".uncollected"), ["11 rejected"])


if __name__ == "__main__":
    unittest.main()
