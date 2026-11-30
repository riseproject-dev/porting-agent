# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Only an exact verified Result becomes an idempotent issue comment."""
import unittest
from unittest.mock import patch

import plan_comment
from tests.test_plan_gate import plan, proposal, task


class TestPlanComment(unittest.TestCase):
    def result(self):
        return {"work_id": "w" * 64, "claim_id": "c" * 64, "artifact_id": 42,
                "digest": "sha256:" + "0" * 64}

    def task(self):
        value = task()
        value["tracking_issue"] = 12
        return value

    def test_render_is_short_bulleted_and_exact_result_marked(self):
        body = plan_comment.render(plan(), self.task(), self.result())
        self.assertIn("## Porting plan: develop", body)
        self.assertIn("### Proposed direction", body)
        self.assertIn("### Dependency and ecosystem evidence", body)
        self.assertIn("| Item | Result |", body)
        self.assertIn("### Documentation", body)
        self.assertIn("### Maintainer reviews", body)
        self.assertIn(plan_comment.marker(self.task(), self.result()), body)
        self.assertLess(len(body.encode()), 60_000)
        # The research is on the issue, folded.
        for name in ("Research coverage", "Full summary and proposal", "Result"):
            self.assertRegex(body, rf"<details>\n<summary>{name}")
        self.assertNotIn("Verified native Result", body.split("<details>")[0])
        self.assertEqual(body.count("<details>"), body.count("</details>"))

    def test_the_visible_part_is_a_third_of_the_old_comment_or_less(self):
        value = plan()
        value["summary"] = ("The project builds wheels with cibuildwheel. " * 30
                            + "One CI matrix row is the only change that is needed.")
        for entry in value["research"].values():
            entry["findings"] = "A long finding about the project. " * 60
        body = plan_comment.render(value, self.task(), self.result())
        visible = body.split("<details>")[0]
        self.assertLess(len(visible), len(body) // 3)
        # Bullets, each a short line.
        self.assertTrue(all(len(line) < 400 for line in visible.splitlines()), visible)

    def test_highlights_are_the_first_bullets_else_the_summary_is_cut_into_bullets(self):
        value = plan()
        value["highlights"] = ["It builds wheels.", "No riscv64 wheel exists.", "Decision: develop."]
        body = plan_comment.render(value, self.task(), self.result())
        self.assertIn("- It builds wheels.\n- No riscv64 wheel exists.\n- Decision: develop.", body)
        del value["highlights"]
        value["summary"] = ("It builds wheels with cibuildwheel. It has no riscv64 wheel on PyPI. "
                            "The plan adds one matrix row.")
        body = plan_comment.render(value, self.task(), self.result())
        self.assertIn("- It builds wheels with cibuildwheel.\n- It has no riscv64 wheel on PyPI.\n"
                      "- The plan adds one matrix row.", body)
        # The whole summary stays on the issue.
        self.assertIn(value["summary"], body.split("<summary>Full summary and proposal</summary>")[1])

    def test_the_project_and_the_path_coverage_are_rendered_bounded_in_the_details(self):
        value = plan()
        body = plan_comment.render(value, self.task(), self.result())
        folded = body.split("<summary>Full summary and proposal</summary>")[1]
        self.assertIn("**Project**", folded)
        self.assertIn("- **Languages:** Python, C", folded)
        self.assertIn("  - pypi `proj`: riscv64 absent ([proj on PyPI](https://pypi.org/project/proj/))", folded)
        self.assertIn("  - build: `.github/workflows/wheels.yml` (The wheel workflow owns", folded)
        self.assertNotIn("{'area'", body)
        # The table keeps the release channels short.
        self.assertIn("| pypi `proj` | no riscv64 |", body)
        value["project"]["languages"] = ["<!-- x", "Go\nInjected"]
        value["project"]["release_channels"][0]["name"] = "a`b<!--"
        body = plan_comment.render(value, self.task(), self.result())
        self.assertNotIn("<!-- x", body)
        self.assertIn("&lt;!-- x, Go Injected", body)
        self.assertIn("`ab&lt;!--`", body)
        older = plan()
        del older["project"]
        self.assertNotIn("**Project**", plan_comment.render(older, self.task(), self.result()))

    def test_only_the_decision_scope_and_next_steps_are_in_the_proposed_direction(self):
        value = plan()
        value["proposal"].update(
            fork_guards="No github.repository guard exists.", build_backends="setuptools",
            release_coverage="PyPI has no riscv64 wheel.",
            required_changes="Add the riscv64 row. Update the README table.")
        body = plan_comment.render(value, self.task(), self.result())
        direction = body.split("### Proposed direction")[1].split("###")[0]
        self.assertIn("- **Decision:** develop", direction)
        self.assertIn("- **Class:** configuration_integration", direction)
        self.assertIn("- **Scope:** 2 paths: `.github/workflows/*`, `README.rst`", direction)
        self.assertIn("  - Add the riscv64 row.\n  - Update the README table.", direction)
        for dropped in ("fork guards", "Fork guards", "Build backends", "Release coverage"):
            self.assertNotIn(dropped, direction)
        # The details keep them.
        folded = body.split("<summary>Full summary and proposal</summary>")[1]
        for kept in ("**Fork guards:**", "**Build backends:**", "**Release coverage:**"):
            self.assertIn(kept, folded)

    def test_arm64_history_is_dropped_and_riscv64_history_stays(self):
        value = plan()
        value["history"] = [
            {"url": "https://github.com/o/r/pull/44", "outcome": "accepted", "reviewers": [],
             "review_urls": [], "decision": "arm64 support with grub-efi, merged by the maintainer."},
            {"url": "https://github.com/o/r/pull/45", "outcome": "rejected", "reviewers": [],
             "review_urls": [], "decision": "riscv64 CI row rejected: no self-hosted runner."}]
        body = plan_comment.render(value, self.task(), self.result())
        prior = body.split("<summary>Relevant prior work")[1]
        self.assertIn("pull/45", prior)
        self.assertNotIn("pull/44", body)
        self.assertRegex(body, r"<summary>Relevant prior work \(1\)</summary>")

    def test_ci_signals_are_shown_when_recorded_and_code_is_fenced(self):
        value = plan()
        self.assertNotIn("### CI", plan_comment.render(value, self.task(), self.result()))
        sha = "a" * 40
        value["ci"] = {"workflows": [{
            "path": ".github/workflows/wheels.yml", "origin": "looks_generated",
            "generator": "cibuildwheel template",
            "actions": [{"name": "actions/checkout", "version": "v4", "sha": sha},
                        {"name": "pypa/cibuildwheel", "version": "v2.21.3"}],
            "toolchain_setup": ["astral-sh/setup-uv"],
            "runners": [{"label": "ubuntu-latest", "custom": False},
                        {"label": "ubuntu-24.04-riscv", "custom": True}],
            "matrix_excerpt": "matrix:\n  os: [ubuntu-latest, macos-latest]",
            "matrix_change_lines": 7,
            "proposed_change": "+      - ubuntu-24.04-riscv"}]}
        body = plan_comment.render(value, self.task(), self.result())
        ci = body.split("### CI")[1].split("###")[0]
        self.assertIn("looks like a stock generated workflow `cibuildwheel template`", ci)
        self.assertIn(f"`actions/checkout@{sha[:12]} (v4)`", ci)
        self.assertIn("`pypa/cibuildwheel@v2.21.3`", ci)
        self.assertIn("setup: `astral-sh/setup-uv`", ci)
        self.assertIn("`ubuntu-24.04-riscv` (custom)", ci)
        self.assertIn("```yaml\nmatrix:\n  os: [ubuntu-latest, macos-latest]\n```", ci)
        self.assertIn("```diff\n+      - ubuntu-24.04-riscv\n```", ci)

    def test_a_stock_workflow_with_a_small_matrix_change_is_one_line(self):
        value = plan()
        value["ci"] = {"workflows": [{
            "path": ".github/workflows/CI.yml", "origin": "generated", "generator": "maturin generate-ci",
            "toolchain_setup": ["actions/setup-python"], "matrix_change_lines": 2}]}
        body = plan_comment.render(value, self.task(), self.result())
        ci = body.split("### CI")[1].split("###")[0].strip().splitlines()
        self.assertEqual(ci, ["- `.github/workflows/CI.yml` is a stock generated workflow "
                              "`maturin generate-ci`: riscv64 is a 2-line matrix change. "
                              "(setup: `actions/setup-python`)"])
        value["ci"]["workflows"][0]["matrix_change_lines"] = 1
        self.assertIn("is a 1-line matrix change.",
                      plan_comment.render(value, self.task(), self.result()))
        # More than four lines is not the simple case: the signals are listed.
        value["ci"]["workflows"][0]["matrix_change_lines"] = 5
        ci = plan_comment.render(value, self.task(), self.result()).split("### CI")[1].split("###")[0]
        self.assertNotIn("matrix change.", ci)
        self.assertIn("  - setup: `actions/setup-python`", ci)

    def test_the_optional_fields_validate_and_older_plans_stay_valid(self):
        import schemas
        value = plan()
        schemas.validate("plan", value)
        value["highlights"] = ["It builds wheels."]
        value["ci"] = {"workflows": [{"path": "a.yml", "origin": "hand_written",
                                      "actions": [{"name": "actions/checkout", "sha": "b" * 40}],
                                      "runners": [{"label": "x", "custom": True}]}]}
        schemas.validate("plan", value)
        value["ci"]["workflows"][0]["origin"] = "stock"
        with self.assertRaises(schemas.SchemaError):
            schemas.validate("plan", value)
        value["ci"]["workflows"][0]["origin"] = "generated"
        value["ci"]["workflows"][0]["actions"][0]["sha"] = "v4"
        with self.assertRaises(schemas.SchemaError):
            schemas.validate("plan", value)

    def test_trusted_worker_ref_is_accepted_without_weakening_workflow_identity(self):
        env = {"GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": "riseproject-dev/porting-agent",
               "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_WORKFLOW": "Planner",
               "GITHUB_REF": "refs/heads/work-queue"}
        self.assertTrue(plan_comment.trusted_runtime(env))
        env["GITHUB_WORKFLOW"] = "Untrusted workflow"
        self.assertFalse(plan_comment.trusted_runtime(env))
        env["GITHUB_WORKFLOW"] = "Controller"
        self.assertFalse(plan_comment.trusted_runtime(env))
        env["PORTING_PLAN_RECOVERY"] = "1"
        self.assertTrue(plan_comment.trusted_runtime(env))

    def test_missing_result_identity_is_rejected(self):
        result = self.result(); del result["claim_id"]
        with self.assertRaises(plan_comment.CommentError):
            plan_comment.publish(plan(), proposal(), self.task(), result, "token", "9")

    def test_new_comment_requires_app_author_but_existing_comment_is_not_rewritten(self):
        result = self.result(); body = plan_comment.render(plan(), self.task(), result)
        new_comment = {"id": 45, "body": body, "html_url": "https://github.com/x", "user": {"login": "riseproject-dev[bot]"}}
        def create(method, path, token, payload=None):
            return [] if path.endswith("?per_page=100") else new_comment
        with patch("plan_comment.request", side_effect=create):
            receipt = plan_comment.publish(plan(), proposal(), self.task(), result, "token", "99",
                                              "riseproject-dev[bot]")
        self.assertEqual(receipt["comment_id"], 45)
        old_comment = dict(new_comment, id=44, user={"login": "github-actions[bot]"})
        calls = []
        def existing(method, path, token, payload=None):
            calls.append(method)
            return [old_comment] if path.endswith("?per_page=100") else old_comment
        with patch("plan_comment.request", side_effect=existing):
            plan_comment.publish(plan(), proposal(), self.task(), result, "token", "99",
                                    "riseproject-dev[bot]")
        self.assertNotIn("POST", calls)

    def test_existing_exact_result_comment_is_reused(self):
        result = self.result()
        body = plan_comment.render(plan(), self.task(), result)
        comment = {"id": 44, "body": body,
                   "html_url": "https://github.com/riseproject-dev/porting-agent/issues/12#issuecomment-44"}
        calls = []
        def fake(method, path, token, payload=None):
            calls.append((method, path))
            return [comment] if path.endswith("?per_page=100") else comment
        with patch("plan_comment.request", side_effect=fake):
            receipt = plan_comment.publish(plan(), proposal(), self.task(), result, "token", "99")
        self.assertEqual(receipt["comment_id"], 44)
        self.assertFalse(any(method == "POST" for method, _ in calls))
