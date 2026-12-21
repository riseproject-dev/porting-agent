# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Only an exact verified Result becomes an idempotent issue comment."""
import re
import unittest
from unittest.mock import patch

from scripts import plan_comment
from tests.test_plan_gate import plan, proposal, task


class TestPlanComment(unittest.TestCase):
    def result(self):
        return {"run_id": "4242", "artifact_id": 42, "name": "porting-out",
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
        from pipeline import schemas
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

    def test_no_text_is_cut_and_the_short_lines_are_shown_whole(self):
        value = plan()
        long = ("The proposal follows the precedent of the aarch64 row in the wheel workflow, "
                "which the maintainers merged after a review of the CI cost and the test coverage. ") * 4
        value["proposal"]["rationale"] = long.strip()
        value["proposal"]["why"] = ["PyPI wheels are built in `o/r-wheels`, not here.",
                                    "(2) Open PR o/r#1636 already adds the riscv64 runner."]
        value["research"]["maintainer_reviews"]["highlights"] = [
            "The maintainer expects signed CLAs, SHA-pinned actions, minimal diffs, and real test validation."]
        value["research"]["maintainer_reviews"]["findings"] = long.strip()
        value["dependency_graph"]["assessment"] = long.strip()
        body = plan_comment.render(value, self.task(), self.result())
        self.assertNotIn("\u2026", body)
        direction = body.split("### Proposed direction")[1].split("###")[0]
        # Each reason is its own bullet; an inline number is dropped.
        self.assertIn("- **Why:**\n  - PyPI wheels are built in `o/r-wheels`, not here.\n"
                      "  - Open PR [`o/r#1636`](https://github.com/o/r/issues/1636) already adds the riscv64 runner.", direction)
        reviews = body.split("### Maintainer reviews")[1].split("<details>")[0]
        self.assertIn("- The maintainer expects signed CLAs, SHA-pinned actions, minimal diffs, "
                      "and real test validation.\n", reviews)
        # The whole texts are in the details.
        self.assertIn(long.strip(), body.split("<summary>Full summary and proposal</summary>")[1])
        self.assertIn(long.strip(), body.split("<summary>Research coverage")[1])
        # A table cell is a whole first sentence.
        self.assertIn("| Dependency graph | " + long.split(". ")[0] + ". |", body)
        # Every path of the scope is listed.
        value["proposal"]["allowed_paths"] = [f"dir{i}/*" for i in range(9)]
        self.assertIn("`dir8/*`", plan_comment.render(value, self.task(), self.result()).split("###")[1])

    def test_the_multiline_markdown_of_a_text_stays_in_its_bullet(self):
        value = plan()
        value["proposal"]["risks"] = "Two risks.\n\n- QEMU is slow.\n- The runner is new."
        folded = plan_comment.render(value, self.task(), self.result()).split(
            "<summary>Full summary and proposal</summary>")[1]
        self.assertIn("- **Risks:** Two risks.\n\n  - QEMU is slow.\n  - The runner is new.", folded)

    def test_people_are_named_without_a_mention(self):
        value = plan()
        value["maintainers"] = [{"name": "Cosimo Lupo (@anthrotype)", "role": "Owns the wheel releases.",
                                 "sources": ["https://github.com/o/r/pull/1"]}]
        value["summary"] = "Reviewed by @eustas and `@anthrotype` in o/r#1."
        body = plan_comment.render(value, self.task(), self.result())
        self.assertIn("- People: Cosimo Lupo ([`@anthrotype`](https://github.com/anthrotype))", body)
        # Each handle is a code span linked to the profile: clickable, notifying no one.
        self.assertIn("Reviewed by [`@eustas`](https://github.com/eustas) and "
                      "[`@anthrotype`](https://github.com/anthrotype) in "
                      "[`o/r#1`](https://github.com/o/r/issues/1).", body)
        self.assertIsNone(re.search(r"(?<![\w`/])@\w", body.replace("`@", "")))

    def test_a_comment_over_its_bound_loses_whole_folded_sections_never_part_of_a_text(self):
        value = plan()
        for entry in value["research"].values():
            entry["findings"] = "A finding that is long enough. " * 250
        body = plan_comment.render(value, self.task(), self.result())
        self.assertLessEqual(len(body.encode()), plan_comment.MAX_BODY)
        coverage = body.split("<summary>Research coverage (11 areas)</summary>")[1].split("</details>")[0]
        self.assertIn("Not shown: too long for one comment. The plan record "
                      "`.state/evidence/plan-example--proj--12-r1.json`", coverage)
        # The other folded sections are whole.
        self.assertIn(value["summary"], body)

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
        result = self.result(); del result["run_id"]
        with self.assertRaises(plan_comment.CommentError):
            plan_comment.publish(plan(), proposal(), self.task(), result, "token", "9")

    APP = "riseproject-dev[bot]"
    URL = "https://github.com/riseproject-dev/porting-agent/issues/12#issuecomment-"

    def api(self, comments):
        """A fake comment API over a mutable list of comments."""
        calls = []
        def fake(method, path, token, payload=None):
            calls.append((method, path))
            if method == "GET" and "/comments?" in path:
                page = int(path.rsplit("page=", 1)[1])
                return comments[(page - 1) * 100:page * 100]
            if method == "POST":
                comments.append({"id": 100 + len(comments), "body": payload["body"], "user": {"login": self.APP},
                                 "html_url": self.URL + "new"})
                return comments[-1]
            found = next(c for c in comments if path.endswith(f"/comments/{c['id']}"))
            if method == "PATCH":
                found["body"] = payload["body"]
            return found
        return fake, calls

    def comment(self, id, body, login=APP):
        return {"id": id, "body": body, "user": {"login": login}, "html_url": self.URL + str(id)}

    def publish(self, comments, result=None, today="2026-12-01"):
        fake, calls = self.api(comments)
        with patch("scripts.plan_comment.request", side_effect=fake):
            receipt = plan_comment.publish(plan(), proposal(), self.task(), result or self.result(), "token", "99",
                                           self.APP, today)
        return receipt, calls

    def second_result(self):
        return dict(self.result(), artifact_id=43)

    def test_the_first_plan_is_posted_with_both_markers_and_no_update_line(self):
        comments = []
        receipt, calls = self.publish(comments)
        self.assertEqual([m for m, _ in calls if m != "GET"], ["POST"])
        body = comments[0]["body"]
        self.assertIn("<!-- upstreaming-plan:example--proj/12 -->", body)
        self.assertIn(plan_comment.marker(self.task(), self.result()), body)
        self.assertNotIn("Plan updated", body)
        self.assertEqual(receipt["comment_id"], comments[0]["id"])

    def test_a_re_plan_edits_the_plan_comment_in_place_with_the_update_line(self):
        comments = []
        self.publish(comments)
        receipt, calls = self.publish(comments, self.second_result(), today="2026-12-02")
        self.assertEqual(len(comments), 1)
        self.assertEqual([m for m, _ in calls if m != "GET"], ["PATCH"])
        body = comments[0]["body"]
        self.assertTrue(body.startswith("_Plan updated on 2026-12-02 after a re-plan._\n\n## Porting plan"))
        self.assertIn(plan_comment.marker(self.task(), self.second_result()), body)
        self.assertNotIn(plan_comment.marker(self.task(), self.result()), body)
        self.assertEqual(receipt["comment_id"], comments[0]["id"])
        # A second re-plan replaces the line, it does not stack another.
        self.publish(comments, self.result(), today="2026-12-03")
        self.assertEqual(comments[0]["body"].count("Plan updated"), 1)
        self.assertIn("2026-12-03", comments[0]["body"])

    def test_a_comment_by_someone_else_with_the_marker_is_never_edited(self):
        forged = self.comment(7, "<!-- upstreaming-plan:example--proj/12 -->\n"
                                 + plan_comment.marker(self.task(), self.result()), "someone")
        comments = [forged]
        before = dict(forged)
        receipt, calls = self.publish(comments)
        self.assertEqual([m for m, _ in calls if m != "GET"], ["POST"])
        self.assertEqual(comments[0], before)
        self.assertNotEqual(receipt["comment_id"], 7)

    def test_the_author_is_required(self):
        with self.assertRaises(plan_comment.CommentError):
            plan_comment.publish(plan(), proposal(), self.task(), self.result(), "token", "99")

    def test_only_the_newest_of_several_plan_comments_is_edited_and_old_ones_stay(self):
        old = plan_comment.render(plan(), self.task(), self.result()).replace(
            "<!-- upstreaming-plan:example--proj/12 -->\n", "")
        comments = [self.comment(1, old), self.comment(2, "hello", "someone"), self.comment(3, old)]
        self.publish(comments, self.second_result())
        self.assertEqual(comments[0]["body"], old)
        self.assertEqual(comments[1]["body"], "hello")
        self.assertIn("Plan updated", comments[2]["body"])
        self.assertIn("<!-- upstreaming-plan:example--proj/12 -->", comments[2]["body"])

    def test_the_same_result_again_changes_nothing_and_keeps_the_update_line(self):
        comments = []
        self.publish(comments)
        self.publish(comments, self.second_result(), today="2026-12-02")
        edited = comments[0]["body"]
        for _ in range(2):
            receipt, calls = self.publish(comments, self.second_result(), today="2026-12-09")
            self.assertEqual([m for m, _ in calls if m != "GET"], [])
            self.assertEqual(comments[0]["body"], edited)
            self.assertEqual(receipt["comment_id"], comments[0]["id"])
        # The recovery path of a Result that was never posted is the same call.
        comments = []
        for _ in range(2):
            self.publish(comments)
        self.assertEqual(len(comments), 1)

    def test_the_listing_is_paginated_with_a_bound(self):
        comments = [self.comment(i, "x", "someone") for i in range(1, 251)]
        _, calls = self.publish(comments)
        listings = [path for method, path in calls if method == "GET" and "/comments?" in path]
        self.assertEqual(len(listings), 3)
        self.assertEqual(len([m for m, _ in calls if m == "POST"]), 1)
        full = [self.comment(i, "x", "someone") for i in range(1, 100 * plan_comment._MAX_PAGES + 1)]
        with patch("scripts.plan_comment.request", side_effect=self.api(full)[0]):
            with self.assertRaises(plan_comment.CommentError):
                plan_comment.publish(plan(), proposal(), self.task(), self.result(), "token", "99", self.APP)

    def at_revision(self, comments, revision, result, today="2026-12-05"):
        fake, calls = self.api(comments)
        value = self.task(); value["revision"] = revision
        p, q = plan(), proposal()
        p["expected_revision"] = q["expected_revision"] = revision
        with patch("scripts.plan_comment.request", side_effect=fake):
            receipt = plan_comment.publish(p, q, value, result, "token", "99", self.APP, today)
        return receipt, calls

    def test_a_stale_replay_never_regresses_the_plan_comment(self):
        comments = []
        self.at_revision(comments, 3, self.result())
        self.assertIn("<!-- upstreaming-plan-revision:3 -->", comments[0]["body"])
        before = comments[0]["body"]
        receipt, calls = self.at_revision(comments, 2, self.second_result())
        self.assertEqual([m for m, _ in calls if m != "GET"], [])
        self.assertEqual(comments[0]["body"], before)
        self.assertEqual(receipt["status"], "stale")

    def test_an_equal_revision_still_edits_and_a_legacy_comment_counts_as_minus_one(self):
        comments = []
        self.at_revision(comments, 3, self.result())
        _, calls = self.at_revision(comments, 3, self.second_result())
        self.assertEqual([m for m, _ in calls if m != "GET"], ["PATCH"])
        legacy = plan_comment.render(plan(), self.task(), self.result()).replace(
            "<!-- upstreaming-plan-revision:1 -->\n", "")
        self.assertEqual(plan_comment.shown_revision(legacy), -1)
        comments = [self.comment(1, legacy)]
        _, calls = self.at_revision(comments, 0, self.second_result())
        self.assertEqual([m for m, _ in calls if m != "GET"], ["PATCH"])
        self.assertIn("<!-- upstreaming-plan-revision:0 -->", comments[0]["body"])

    def test_the_update_line_wording(self):
        self.assertEqual(plan_comment.update_line("2026-12-01"), "_Plan updated on 2026-12-01 after a re-plan._\n\n")
