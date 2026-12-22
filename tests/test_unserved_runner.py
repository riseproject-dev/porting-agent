# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""A job of a fork queued on a runner label no runner of the fork serves is
read as cancelled for ``unsupported_runner`` once it has waited
``UNSERVED_RUNNER_MINUTES``, so the repair disables it instead of the head
waiting 24 hours for GitHub to end the job."""

import unittest
from datetime import datetime, timedelta
from unittest import mock

from pipeline import ci_evidence, collect, observe_ci
from tests.helpers import NOW, contribution, policy, runner_loss

HEAD = "b29a8f49374004d650cf312e9c31848953e5ae60"
T = datetime.fromisoformat(NOW)


def ago(minutes):
    return (T - timedelta(minutes=minutes)).isoformat()


def job(i, name, labels, *, status="completed", conclusion="success", started=None):
    return {"id": i, "run_id": 7, "run_attempt": 1, "name": name, "status": status,
            "conclusion": conclusion, "started_at": started or ago(120), "completed_at": None,
            "labels": list(labels), "runner_name": None, "runner_id": None, "head_sha": HEAD}


class TestLabels(unittest.TestCase):
    def test_served_labels(self):
        for label in ("ubuntu-latest", "ubuntu-24.04", "ubuntu-22.04-arm", "windows-2022",
                      "windows-latest", "windows-11-arm", "macos-15", "macos-15-large",
                      "macos-26-intel", "macos-30", "windows-2025-vs2026",
                      "windows-11-vs2026-arm", "xcode-27",
                      "macos-latest-xlarge", "self-hosted", "Linux", "ubuntu-24.04-riscv"):
            self.assertEqual(ci_evidence.unserved_labels([label]), [], label)

    def test_unserved_labels(self):
        self.assertEqual(ci_evidence.unserved_labels(
            ["windows-2022-8-core", "ubuntu-24.04", "gpu"]), ["windows-2022-8-core", "gpu"])

    def test_a_hosted_image_github_removed_is_unserved(self):
        for label in ("ubuntu-20.04", "windows-2019", "macos-13", "macOS-13", "macos-14",
                      "macos-13-large", "macos-12"):
            self.assertEqual(ci_evidence.unserved_labels([label]), [label], label)

    def test_a_self_hosted_architecture_other_than_riscv64_is_unserved(self):
        self.assertEqual(ci_evidence.unserved_labels(["Linux", "ARM64"]), ["ARM64"])
        self.assertEqual(ci_evidence.unserved_labels(["self-hosted", "linux", "x64"]), ["x64"])
        self.assertEqual(ci_evidence.unserved_labels(["self-hosted", "Linux", "RISCV64"]), [])


class TestMarkUnserved(unittest.TestCase):
    def test_marks_only_a_long_queued_job_on_an_unserved_label(self):
        jobs = [job(1, "win", ["windows-2022-8-core"], status="queued", conclusion=None),
                job(2, "win new", ["windows-2022-8-core"], status="queued", conclusion=None,
                    started=ago(10)),
                job(3, "win hosted", ["windows-2022"], status="queued", conclusion=None),
                job(4, "riscv", ["ubuntu-24.04-riscv"], status="queued", conclusion=None),
                job(5, "done", ["windows-2022-8-core"]),
                job(6, "arm", ["Linux", "ARM64"], status="queued", conclusion=None),
                job(7, "retired", ["macos-13"], status="queued", conclusion=None)]
        marked = ci_evidence.mark_unserved(jobs, NOW)
        self.assertEqual([j["id"] for j in marked], [1, 6, 7])
        self.assertEqual((jobs[0]["status"], jobs[0]["conclusion"], jobs[0]["cancel_cause"]),
                         ("completed", "cancelled", "unsupported_runner"))
        self.assertTrue(ci_evidence.job_cancelled(jobs[0]))
        self.assertEqual([j["status"] for j in jobs[1:4]], ["queued"] * 3)

    def test_a_job_with_a_runner_is_never_marked(self):
        running = dict(job(1, "win", ["windows-2022-8-core"], status="queued", conclusion=None),
                       runner_name="some-runner")
        self.assertEqual(ci_evidence.mark_unserved([running], NOW), [])


class TestDevelopmentObservation(unittest.TestCase):
    def snapshot(self, *, win_started):
        run = {"id": 7, "head_sha": HEAD, "run_attempt": 1, "status": "in_progress",
               "conclusion": None, "workflow_id": 10, "event": "pull_request",
               "path": ".github/workflows/ci.yml"}
        return collect.CiSnapshot(
            repository={"id": 2, "full_name": "riseproject-upstreaming/proj"}, head_sha=HEAD,
            runs=[run],
            jobs_by_run={7: [job(70, "build riscv64", ["ubuntu-24.04-riscv"]),
                             job(71, "Windows MSVC", ["windows-2022-8-core"], status="queued",
                                 conclusion=None, started=win_started)]},
            artifacts_by_run={})

    def record(self):
        rec = contribution(phase="development", activity="waiting_ci", revision=5,
                           last_ci_evidence_id=None)
        rec["fork"] = dict(rec["fork"], repository_id=2, name="riseproject-upstreaming/proj",
                           head_sha=HEAD, pr_number=1)
        rec["pending_feedback_evidence_ids"] = []
        return rec

    def observe(self, snapshot):
        with mock.patch("pipeline.observe_ci.collect.branch_head", return_value={"head": HEAD}), \
             mock.patch("pipeline.observe_ci.collect.development_review_feedback", return_value=None), \
             mock.patch("pipeline.observe_ci.collect.ci_snapshot", return_value=snapshot), \
             mock.patch("pipeline.observe_ci.collect.classify_interruptions", side_effect=runner_loss()):
            return observe_ci.observe(object(), contributions={"c": self.record()}, contracts={},
                                      policy=policy(), now=NOW, evidence={})

    def test_long_queued_unserved_job_is_a_cancel_for_the_repair(self):
        obs = self.observe(self.snapshot(win_started=ago(90)))
        events = [e for kind, e in obs.staged if kind == "events"]
        self.assertEqual([e["details"]["verb"] for e in events], ["record_ci_cancelled"])
        self.assertEqual(events[0]["details"]["cancelled_jobs"],
                         [{"name": "Windows MSVC", "cause": "unsupported_runner"}])
        evidence = [e for kind, e in obs.staged if kind == "evidence"][0]
        self.assertEqual(ci_evidence.cancelled_jobs(evidence),
                         [{"name": "Windows MSVC", "cause": "unsupported_runner",
                           "runner_labels": ["windows-2022-8-core"]}])
        entry = obs.report[0]
        self.assertTrue(any("no runner of the fork serves" in p for p in entry["ci"]["problems"]))

    def test_recently_queued_unserved_job_keeps_ci_pending(self):
        obs = self.observe(self.snapshot(win_started=ago(20)))
        self.assertEqual(obs.staged, [])
        self.assertEqual(obs.report[0]["ci"]["state"], "pending")


if __name__ == "__main__":
    unittest.main()
