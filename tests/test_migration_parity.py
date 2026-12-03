# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Root-module, CLI and golden contracts."""

from __future__ import annotations

import copy
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import engine
import state
from common import canonical_json
from tests.helpers import contribution

ROOT = Path(__file__).parents[1]
GOLDEN = json.loads((ROOT / "tests/fixtures/cli-golden.json").read_text())
PYTHON = sys.executable


def run_module(*args: str, cwd: Path = ROOT) -> subprocess.CompletedProcess[str]:
    environment = os.environ.copy()
    environment.pop("PYTHONPATH", None)
    return subprocess.run(
        [PYTHON, "-m", *args],
        cwd=cwd,
        env=environment,
        text=True,
        capture_output=True,
        check=False,
    )


def normalized_without_at(value: dict) -> dict:
    value = json.loads(json.dumps(value))
    value.pop("at", None)
    if isinstance(value.get("controller"), dict):
        value["controller"].pop("at", None)
    return value


class TestRootModuleMigration(unittest.TestCase):
    def test_import_every_root_module_without_custom_pythonpath(self):
        modules = sorted(path.stem for path in ROOT.glob("*.py"))
        self.assertGreaterEqual(len(modules), 30)
        command = "import " + ", ".join(modules)
        environment = os.environ.copy()
        environment.pop("PYTHONPATH", None)
        result = subprocess.run(
            [PYTHON, "-c", command],
            cwd=ROOT,
            env=environment,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_removed_package_and_aggregate_are_not_reintroduced(self):
        self.assertFalse((ROOT / "upstreaming").exists())
        self.assertFalse((ROOT / "src").exists())
        self.assertFalse((ROOT / "porting_agent.py").exists())
        self.assertFalse((ROOT / "__main__.py").exists())
        for path in [*ROOT.glob("*.py"), *ROOT.glob("scripts/**/*.py")]:
            source = path.read_text()
            self.assertNotRegex(source, r"(?m)^\s*from\s+\.")
            self.assertNotIn("python -m upstreaming", source)
            self.assertNotRegex(source, r"(?m)^\s*(from|import)\s+upstreaming\b")
            self.assertNotRegex(source, r"[\"']upstreaming/")

    def test_flattened_modules_have_no_stale_package_root_arithmetic(self):
        for path in ROOT.glob("*.py"):
            source = path.read_text()
            self.assertNotRegex(source, r"Path\(__file__\).*parents\[")
            self.assertNotIn("PACKAGE_DIR", source)
        expected_script_roots = {
            "scripts/audit_repository_settings.py": "parents[1]",
            "scripts/dependencies/sync.py": "parents[2]",
            # The status page reads the lifecycle table of the repository root.
            "scripts/generate_doc.py": "parents[1]",
        }
        observed = {}
        for path in ROOT.glob("scripts/**/*.py"):
            matches = re.findall(r"parents\[[0-9]+\]", path.read_text())
            if matches:
                observed[path.relative_to(ROOT).as_posix()] = matches
        self.assertEqual(
            observed,
            {relative: [expression] for relative, expression in expected_script_roots.items()},
        )

    def test_schema_policy_and_state_resolution_ignore_process_cwd(self):
        with tempfile.TemporaryDirectory() as temporary:
            cwd = Path(temporary)
            state_root = cwd / "empty-state"
            state_root.mkdir()
            result = subprocess.run(
                [PYTHON, str(ROOT / "state.py"), "validate", str(state_root)],
                cwd=cwd,
                env={key: value for key, value in os.environ.items() if key != "PYTHONPATH"},
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("projects: 0 valid", result.stdout)


class TestCliContracts(unittest.TestCase):
    def test_help_for_every_new_entry_point(self):
        commands = (
            ("state", "validate", "--help"),
            ("state", "check-diff", "--help"),
            ("triggers", "audit", "--help"),
            ("commands", "parse", "--help"),
            ("capacity", "observe", "--help"),
            ("reconcile", "--help"),
        )
        for command in commands:
            with self.subTest(command=command):
                result = run_module(*command)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("usage:", result.stdout)

    def test_frozen_old_cli_captures_match_new_commands(self):
        captures = GOLDEN["captures"]
        self.assertEqual(GOLDEN["sourceCommit"], "c21e458f67541af8b6e988eda7a20e30fbad201d")
        with tempfile.TemporaryDirectory() as temporary:
            fixture = Path(temporary)
            workflows = fixture / ".github/workflows"
            workflows.mkdir(parents=True)

            result = run_module("state", "validate", str(fixture))
            expected = captures["state.validate"]
            # The frozen capture lists the operation records, a state kind
            # that no longer exists: every other line is unchanged.
            self.assertIn("operations: 0 valid\n", expected["stdout"])
            self.assertEqual((result.returncode, result.stdout, result.stderr),
                             (expected["exit"],
                              expected["stdout"].replace("operations: 0 valid\n", ""),
                              expected["stderr"]))

            result = run_module("triggers", "audit", "--root", str(fixture),
                                "--paths", "README.md")
            expected = captures["triggers.audit"]
            self.assertEqual(result.returncode, expected["exit"])
            self.assertEqual(json.loads(result.stdout), expected["json"])
            self.assertEqual(result.stderr, expected["stderr"])

            command_file = fixture / "command.txt"
            command_file.write_text('/upstreaming pause reason="maintenance"\n')
            result = run_module("commands", "parse", str(command_file))
            expected = captures["commands.parse"]
            self.assertEqual(result.returncode, expected["exit"])
            self.assertEqual(json.loads(result.stdout), expected["json"])
            self.assertEqual(result.stderr, expected["stderr"])

            result = run_module(
                "capacity",
                "observe",
                "--file",
                str(ROOT / "tests/fixtures/capacity-usage.json"),
            )
            expected = captures["capacity.observe"]
            self.assertEqual(result.returncode, expected["exit"])
            self.assertEqual(json.loads(result.stdout), expected["json"])
            self.assertEqual(result.stderr, expected["stderr"])

            result = run_module("reconcile", "--root", str(fixture), "--offline")
            expected = captures["reconcile"]
            self.assertEqual(result.returncode, expected["exit"])
            # The capture predates the effects pass: the reports of the
            # operation records and of the launched workflows are gone, and
            # the report of the effects is new. Everything else is unchanged.
            report = copy.deepcopy(expected["jsonWithoutAt"])
            for key in ("development_prs", "dev_pr_requests", "handoff_requests", "handoffs",
                        "ci_reruns"):
                self.assertEqual(report.pop(key), [])
            for key in ("operations", "dev_pr_requests", "handoff_requests"):
                self.assertEqual(report["controller"].pop(key), [])
            report["effects"] = report["controller"]["effects"] = []
            self.assertEqual(normalized_without_at(json.loads(result.stdout)), report)
            self.assertEqual(result.stderr, expected["stderr"])

    def test_state_check_diff_argument_and_output_contract(self):
        with tempfile.TemporaryDirectory() as temporary:
            repository = Path(temporary)
            subprocess.run(["git", "init", "-q", str(repository)], check=True)
            git = ["git", "-C", str(repository), "-c", "user.name=test", "-c",
                   "user.email=test@example.com"]
            subprocess.run([*git, "commit", "--allow-empty", "-qm", "base"], check=True)
            base = subprocess.run(
                ["git", "-C", str(repository), "rev-parse", "HEAD"],
                text=True, capture_output=True, check=True,
            ).stdout.strip()
            record = contribution()
            relative = state.record_path("contributions", record)
            path = repository / relative
            path.parent.mkdir(parents=True)
            payload = canonical_json(record)
            path.write_text(payload)
            subprocess.run(["git", "-C", str(repository), "add", relative], check=True)
            subprocess.run([*git, "commit", "-qm", "state"], check=True)
            candidate = subprocess.run(
                ["git", "-C", str(repository), "rev-parse", "HEAD"],
                text=True, capture_output=True, check=True,
            ).stdout.strip()
            result = run_module(
                "state", "check-diff", base, candidate, "--repo", str(repository)
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                json.loads(result.stdout),
                {"ok": True, "changed": 1, "bytes": len(payload.encode())},
            )
            self.assertEqual(result.stderr, "")


class TestWorkflowCommands(unittest.TestCase):
    def test_workflow_python_commands_use_root_modules_or_scripts(self):
        workflow_root = ROOT / ".github/workflows"
        paths = [
            *(
                path
                for path in workflow_root.glob("*.yml")
                if not path.name.endswith(".lock.yml")
            ),
            *workflow_root.glob("*.md"),
        ]
        for path in paths:
            text = path.read_text()
            self.assertNotIn("python -m upstreaming", text)
            self.assertNotRegex(text, r"python\s+upstreaming/")
            approved_modules = {path.stem for path in ROOT.glob("*.py")} | {"unittest"}
            for invocation in re.findall(r"python\s+-m\s+([A-Za-z0-9_.-]+)", text):
                self.assertIn(invocation, approved_modules)
            for script in re.findall(r"python\s+([^\s]+\.py)", text):
                self.assertTrue(
                    script.startswith(("scripts/", "native-artifact-compat/scripts/")),
                    script,
                )


class TestRerunFenceMigration(unittest.TestCase):
    """`budget.reruns.answered_ci_evidence_id`, the fence of the CI run a
    `request_ci_rerun` answered before the trusted rerun, is removed by the
    record migration whatever its value; nothing else changes."""

    def test_the_key_is_dropped_once(self):
        import schemas
        for value in ("ci-2-777-1", None):
            with self.subTest(value=value):
                rec = contribution()
                rec["budget"]["reruns"] = dict(rec["budget"]["reruns"],
                                               answered_ci_evidence_id=value)
                self.assertTrue(schemas.errors("contribution", rec))
                self.assertTrue(state.needs_field_migration(rec))
                new, event = state.migrate_record_fields(rec, now="2026-11-23T13:00:00+00:00")
                self.assertNotIn("answered_ci_evidence_id", new["budget"]["reruns"])
                self.assertEqual(new["budget"]["reruns"],
                                 {k: v for k, v in rec["budget"]["reruns"].items()
                                  if k != "answered_ci_evidence_id"})
                self.assertEqual(event["details"]["removed"],
                                 ["budget.reruns.answered_ci_evidence_id"])
                self.assertEqual(event["details"]["added"], [])
                self.assertEqual({k: v for k, v in new.items() if k not in ("budget", "updated_at")},
                                 {k: v for k, v in rec.items() if k not in ("budget", "updated_at")})
                schemas.validate("contribution", new)
                self.assertFalse(state.needs_field_migration(new))

    def test_the_retired_refresh_flag_is_removed_whatever_its_value(self):
        import schemas
        for value in (True, False):
            with self.subTest(value=value):
                rec = contribution()
                legacy = dict(rec, automatic_refresh_used=value)
                self.assertTrue(schemas.errors("contribution", legacy))
                self.assertTrue(state.needs_field_migration(legacy))
                self.assertEqual(state.migrated_view("contributions", legacy), rec)
                new, event = state.migrate_record_fields(legacy, now="2026-11-23T13:00:00+00:00")
                self.assertNotIn("automatic_refresh_used", new)
                self.assertEqual(event["details"]["removed"], ["automatic_refresh_used"])
                self.assertEqual(event["details"]["added"], [])
                self.assertEqual({k: v for k, v in new.items() if k != "updated_at"},
                                 {k: v for k, v in rec.items() if k != "updated_at"})
                schemas.validate("contribution", new)
                self.assertFalse(state.needs_field_migration(new))

    def test_the_live_record_needs_no_field_beyond_the_retired_ones(self):
        path = ROOT / "tests/fixtures/live-ciso8601-gate/contribution.json"
        import schemas
        rec = state.migrate_names("contributions", json.loads(path.read_text()))[0]
        # The retired fields (`next_poll_at`, the held patch, the review
        # comments, the count of failed reviews and the open operation) are removed by the
        # evented field migration, the counters of the budget are merged into
        # the four that replaced them, and nothing else changes.
        if state.needs_field_migration(rec):
            new, event = state.migrate_record_fields(rec, now="2026-11-23T13:00:00+00:00")
            self.assertEqual(event["details"]["added"],
                             ["budget.failed_tasks", "budget.github_failures",
                              "budget.reruns.count"])
            merged = {f"budget.{name}" for name in (
                *engine.MERGED_STREAK_FIELDS, *engine.MERGED_READ_FIELDS,
                *engine.MERGED_CALL_FIELDS)} \
                | {f"budget.reruns.{name}" for name in engine.MERGED_RERUN_FIELDS}
            self.assertLessEqual(set(event["details"]["removed"]),
                                 {"next_poll_at", "held_patch", "review_comments",
                                  "budget.review_rejections", "submission_review_id",
                                  "active_operation_id"} | merged)
            self.assertEqual({k for k in new if new[k] != rec.get(k)}
                             - {"updated_at"}, {"budget"})
            rec = new
        schemas.validate("contribution", rec)
        self.assertFalse(state.needs_field_migration(rec))
