# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Receipts are collected from the artifact index, not from a filtered run
listing, with a fake `gh` whose filtered listing lags: it omits a completed
run whose artifact is indexed (run 46446863516 of the live repository,
completed at 15:09:18Z and still missing from
`runs?status=completed&branch=main&event=workflow_dispatch` minutes later)."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path

import yaml

import reconcile

ROOT = Path(__file__).parents[1]
REPO = "o/r"
DEV_PR = ".github/workflows/dev-pr.yml"
FAKE_GH = """#!/bin/sh
# gh api PATH [--jq EXPR] over the files of $FAKE.
echo "$2" >> "$FAKE/calls"
case "$2" in
    */actions/artifacts?name=*)
        page=$(printf '%s' "$2" | sed -n 's/.*[?&]page=\\([0-9]*\\).*/\\1/p')
        name=$(printf '%s' "$2" | sed -n 's/.*[?&]name=\\([^&]*\\).*/\\1/p')
        file="$FAKE/index-$name-$page.json" ;;
    */actions/artifacts/*/zip)
        id=${2%/zip}; id=${id##*/}
        cat "$FAKE/zip-$id"; exit ;;
    */actions/workflows/*/runs*)
        # The listing the lag leaves out the run; it is never read as truth.
        file="$FAKE/listing.json" ;;
    */actions/runs/*)
        run=${2##*/}
        file="$FAKE/run-$run.json" ;;
    *) echo "unexpected $2" >&2; exit 1 ;;
esac
[ -f "$file" ] || { echo "HTTP 404: $2" >&2; exit 1; }
if [ "${3:-}" = --jq ]; then jq -r "$4" "$file"; else cat "$file"; fi
"""


def run_body(run: int, *, path: str = DEV_PR, status: str = "completed", branch: str = "main",
             event: str = "workflow_dispatch", repo: str = REPO, head_repo: str | None = None,
             title: str = "Development PR op-0123456789abcdef01234567") -> dict:
    return {"id": run, "path": path, "status": status, "head_branch": branch, "event": event,
            "repository": {"full_name": repo},
            "head_repository": {"full_name": head_repo or repo}, "display_title": title}


def receipt_zip(run: int) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("outcome.json", json.dumps({"status": "created", "run": run}))
    return buffer.getvalue()


@unittest.skipUnless(shutil.which("jq") and shutil.which("unzip"), "jq and unzip needed")
class Fixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.fake = self.root / "fake"
        self.work = self.root / "work"
        for directory in (self.fake, self.work, self.root / "bin", self.root / "tmp"):
            directory.mkdir()
        gh = self.root / "bin/gh"
        gh.write_text(FAKE_GH)
        gh.chmod(0o755)
        (self.work / "scripts").symlink_to(ROOT / "scripts")
        (self.fake / "listing.json").write_text(json.dumps({"workflow_runs": []}))
        self.env = dict(os.environ, PATH=f"{self.root / 'bin'}:{os.environ['PATH']}",
                        FAKE=str(self.fake), GITHUB_REPOSITORY=REPO, GH_TOKEN="t",
                        RUNNER_TEMP=str(self.root / "tmp"))

    def index(self, name: str, artifacts: list[tuple[int, int]]) -> None:
        body = {"artifacts": [{"id": art, "expired": False, "expires_at": "2026-12-30T00:00:00Z",
                               "workflow_run": {"id": run}} for run, art in artifacts]}
        (self.fake / f"index-{name}-1.json").write_text(json.dumps(body))

    def run_on(self, run: int, body: dict | None = None, artifact: int | None = None) -> None:
        (self.fake / f"run-{run}.json").write_text(json.dumps(body or run_body(run)))
        if artifact is not None:
            (self.fake / f"zip-{artifact}").write_bytes(receipt_zip(run))

    def calls(self) -> list[str]:
        path = self.fake / "calls"
        return path.read_text().split() if path.exists() else []

    def sh(self, *argv: str, **env) -> subprocess.CompletedProcess:
        return subprocess.run(list(argv), cwd=self.work, env=dict(self.env, **env),
                              capture_output=True, text=True)


class TestCollectReceipts(Fixture):
    def collect(self, *extra: str, **env) -> subprocess.CompletedProcess:
        return self.sh("scripts/collect_receipts.sh", "porting-development-pr", "development-prs",
                       *(extra or (DEV_PR,)), **env)

    def test_a_completed_run_the_filtered_listing_omits_is_still_collected(self):
        self.index("porting-development-pr", [(46446863516, 9001)])
        self.run_on(46446863516, artifact=9001)
        result = self.collect()
        self.assertEqual(result.returncode, 0, result.stderr)
        directory = self.work / "development-prs/46446863516"
        self.assertEqual(json.loads((directory / "outcome.json").read_text())["status"],
                         "created")
        self.assertEqual((directory / "artifact-id").read_text(), "9001")
        # The listing is not consulted: one read of the run, none of the lagging list.
        self.assertFalse([call for call in self.calls() if "/workflows/" in call])
        self.assertEqual([call for call in self.calls() if "/actions/runs/" in call],
                         [f"/repos/{REPO}/actions/runs/46446863516"])

    def test_a_run_that_is_not_trusted_is_not_collected(self):
        cases = {
            "other workflow": run_body(1, path=".github/workflows/handoff.yml"),
            "other branch": run_body(2, branch="feature"),
            "other event": run_body(3, event="push"),
            "other repository": run_body(4, repo="evil/r"),
            "fork head": run_body(5, head_repo="evil/r"),
            "run id mismatch": run_body(99),
        }
        for number, (why, body) in enumerate(cases.items(), start=1):
            self.run_on(number, body, artifact=9000 + number)
        self.index("porting-development-pr", [(n, 9000 + n) for n in range(1, len(cases) + 1)])
        result = self.collect()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(list((self.work / "development-prs").iterdir()), [], cases.keys())

    def test_a_run_in_flight_with_an_artifact_joins_the_in_flight_inventory_once(self):
        self.index("porting-development-pr", [(7, 9007), (8, 9008)])
        self.run_on(7, run_body(7, status="in_progress"), artifact=9007)
        self.run_on(8, run_body(8, status="queued", title="Development PR op-aaaaaaaaaaaaaaaaaaaaaaaa"),
                    artifact=9008)
        flight = self.work / "development-pr-runs.json"
        flight.write_text(json.dumps([{"id": 8, "status": "queued",
                                       "title": "Development PR op-aaaaaaaaaaaaaaaaaaaaaaaa"}]))
        result = self.sh("scripts/collect_receipts.sh", "porting-development-pr", "development-prs",
                         "--in-flight", "development-pr-runs.json", DEV_PR)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(list((self.work / "development-prs").iterdir()), [])
        entries = json.loads(flight.read_text())
        self.assertEqual(sorted(entry["id"] for entry in entries), [7, 8])
        # The reconciler reads it as the run of its operation, in flight.
        self.assertEqual(
            reconcile._handoff_runs(str(flight), reconcile.DEVELOPMENT_PR_RUN_PREFIX),
            {"op-0123456789abcdef01234567": 7, "op-aaaaaaaaaaaaaaaaaaaaaaaa": 8})

    def test_an_unobserved_in_flight_inventory_stays_unobserved(self):
        self.index("porting-development-pr", [(7, 9007)])
        self.run_on(7, run_body(7, status="in_progress"), artifact=9007)
        result = self.sh("scripts/collect_receipts.sh", "porting-development-pr", "development-prs",
                         "--in-flight", "development-pr-runs.json", DEV_PR)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.work / "development-pr-runs.json").exists())

    def test_reads_are_bounded_newest_first_and_one_failed_read_does_not_stop_the_rest(self):
        artifacts = [(100 + n, 9100 + n) for n in range(25)]
        self.index("porting-development-pr", artifacts)
        for run, artifact in artifacts:
            if run != 124:  # the newest run cannot be read
                self.run_on(run, artifact=artifact)
        result = self.collect()
        self.assertEqual(result.returncode, 0, result.stderr)
        collected = sorted(int(path.name) for path in (self.work / "development-prs").iterdir())
        # 20 reads of the newest runs; the unreadable one is among them.
        self.assertEqual(collected, list(range(105, 124)))
        self.assertIn("run 124 could not be read", result.stderr)

    def test_the_ci_rerun_receipt_of_either_workflow_is_collected(self):
        self.index("porting-ci-rerun", [(11, 9011), (12, 9012)])
        self.run_on(11, run_body(11, path=".github/workflows/dev-pr.yml"), artifact=9011)
        self.run_on(12, run_body(12, path=".github/workflows/handoff.yml"), artifact=9012)
        result = self.sh("scripts/collect_receipts.sh", "porting-ci-rerun", "ci-reruns",
                         ".github/workflows/dev-pr.yml", ".github/workflows/handoff.yml")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(sorted(path.name for path in (self.work / "ci-reruns").iterdir()),
                         ["11", "12"])

    def test_an_index_that_cannot_be_read_collects_nothing_and_does_not_fail_the_step(self):
        result = self.collect()  # no index file: the fake answers 404
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("artifact index unavailable", result.stderr)
        self.assertEqual(list((self.work / "development-prs").iterdir()), [])


class TestPublicationCollector(Fixture):
    """The publication step of the controller, run as written with the fake gh."""

    def step_script(self) -> str:
        workflow = yaml.safe_load((ROOT / ".github/workflows/controller.yml").read_text())
        steps = workflow["jobs"]["reconcile"]["steps"]
        return next(step["run"] for step in steps
                    if "publications/.inventory" in step.get("run", ""))

    def test_an_indexed_run_the_listing_lags_on_is_in_the_inventory(self):
        run, artifact = 555, 9555
        self.index("porting-publication", [(run, artifact)])
        self.run_on(run, run_body(run, path=".github/workflows/worker.lock.yml",
                                  status="in_progress", event="workflow_dispatch"))
        state = self.work / ".state/contributions"
        state.mkdir(parents=True)
        (state / "c.json").write_text(json.dumps({"processed_results": [str(artifact)]}))
        result = self.sh("bash", "-c", self.step_script(), GH_TOKEN="t")
        self.assertEqual(result.returncode, 0, result.stderr)
        inventory = (self.work / "publications/.inventory").read_text().split()
        self.assertIn(str(run), inventory)
        self.assertTrue((self.work / "publications/.listed-at").exists())
        self.assertEqual((self.work / "publications/.processed").read_text().split(),
                         [str(run), str(artifact)])
        _uncollected, listed, _at = reconcile.publication_collection(str(self.work / "publications"))
        self.assertIn(str(run), listed)

    def test_a_run_of_another_workflow_is_not_added(self):
        self.index("porting-publication", [(556, 9556)])
        self.run_on(556, run_body(556, path=".github/workflows/dev-pr.yml"))
        result = self.sh("bash", "-c", self.step_script(), GH_TOKEN="t")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("556", (self.work / "publications/.inventory").read_text().split())


if __name__ == "__main__":
    unittest.main()
