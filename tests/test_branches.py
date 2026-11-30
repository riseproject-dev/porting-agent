# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Each contribution has its own fork branches, allocated unique on its fork,
and every reader takes them from the record.

The live case is ``example-org--widget/6`` (upstream ``example-org/widget``,
tracking issue 6), whose fork ``riseproject-upstreaming/widget`` already holds
``riscv64-dev`` and ``riscv64`` of ``sample-dev--widget/3``
(``tests/fixtures/live-widget-fork-clash``, as committed)."""

from __future__ import annotations

import copy
import json
import unittest
from pathlib import Path

import branches
import ci_rerun
import collect
import dev_pr
import engine
import handoff
import lifecycle
import observe_ci
import publisher
import reconcile
import recovery
import schemas
import state
from tests.helpers import NOW, SHA_A, SHA_B, SHA_C, contribution, policy

LIVE = Path(__file__).parent / "fixtures" / "live-widget-fork-clash"
FORK = "riseproject-upstreaming/widget"
UP = "example-org/widget"
UP_ID = 483227586
OTHER_ID = 1468806020
FORK_ID = 1469259163
LEGACY = ("riscv64-dev", "riscv64")


def load(name: str) -> dict:
    return json.loads((LIVE / name).read_text())


def form(target: str = "_No response_") -> str:
    return ("### Upstream repository\n\nhttps://github.com/example-org/widget\n\n### Packages\n\n"
            f"_No response_\n\n### Upstream target branch\n\n{target}\n\n### Additional notes\n\n"
            "_No response_")


def collides(a: str, b: str) -> bool:
    """Whether refs ``a`` and ``b`` cannot coexist in one repository."""
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")

class TestNames(unittest.TestCase):
    def test_the_base_branch_of_the_live_case(self):
        dev, up = branches.allocate(UP, None, 6, set(LEGACY) | {"main"})
        self.assertEqual(branches.base_of(up), "riscv64-example-org-base")
        self.assertTrue(branches.valid_base("riscv64-example-org-base"))
        self.assertFalse(branches.valid("riscv64-example-org-base"))
        self.assertFalse(branches.valid_base("main"))
        self.assertFalse(branches.valid_base("riscv64-base-base"))

    def test_a_name_never_is_another_contributions_base_branch(self):
        # A target branch named `base` would make the upstream branch the
        # base branch of the contribution without a target branch: it takes
        # the issue number whatever is held, and never ends in `-base`.
        dev, up = branches.allocate(UP, "base", 7, set())
        self.assertEqual((dev, up), ("riscv64-example-org-base-7-dev", "riscv64-example-org-base-7"))
        self.assertEqual(branches.choices(UP, "Base", 7), ("riscv64-example-org-base-7",))
        # A held base branch makes the name beside it taken.
        held = {branches.base_of("riscv64-example-org")}
        self.assertEqual(branches.allocate(UP, None, 6, held)[1], "riscv64-example-org-6")
        # Whatever is allocated, no name of one contribution is a name of another.
        names: set[str] = set(LEGACY)
        for target, issue in ((None, 1), ("base", 2), (None, 3), ("dev", 4), ("base-dev", 5),
                              ("x-base", 6), ("dev", 7)):
            dev, up = branches.allocate(UP, target, issue, names)
            own = {dev, up, branches.base_of(up)}
            self.assertFalse(own & names, (target, own & names))
            self.assertFalse(dev.endswith("-base") or up.endswith("-base"))
            for new in own:
                for old in names:
                    self.assertFalse(collides(new, old), (new, old))
            names |= own

    def test_the_live_case_and_the_owner_examples(self):
        self.assertEqual(branches.allocate(UP, None, 6, set(LEGACY)),
                         ("riscv64-example-org-dev", "riscv64-example-org"))
        self.assertEqual(branches.allocate(UP, "feature-awesome", 6, set()),
                         ("riscv64-example-org-feature-awesome-dev",
                          "riscv64-example-org-feature-awesome"))

    def test_the_repository_name_is_not_in_the_name(self):
        self.assertEqual(branches.base_name("Some.Owner/project", None), "riscv64-some-owner")
        self.assertFalse(branches.valid("main"))
        self.assertFalse(branches.valid("release-1"))

    def test_parts_are_sanitised_to_lowercase_letters_digits_and_dashes(self):
        for upstream, target, expected in (
                ("Foo_Bar/x", None, "riscv64-foo-bar"),
                ("a/x", "release/2.x", "riscv64-a-release-2-x"),
                ("a/x", "--Weird__Branch..", "riscv64-a-weird-branch"),
                ("a/x", "feature/awesome", "riscv64-a-feature-awesome")):
            with self.subTest(upstream=upstream, target=target):
                dev, up = branches.allocate(upstream, target, 1, set())
                self.assertEqual(up, expected)
                self.assertRegex(up, r"^[a-z0-9]+(-[a-z0-9]+)*$")
                self.assertEqual(dev, up + "-dev")
                self.assertTrue(branches.valid(dev) and branches.valid(up))

    def test_names_are_bounded(self):
        dev, up = branches.allocate("o" * 39 + "/x", "b" * 250, 123456789, {"x"})
        self.assertLessEqual(len(up), branches.NAME_MAX)
        self.assertIsNone(branches.problem({"head_ref": dev, "upstream_ref": up,
                                            "base_ref": branches.base_of(up)}))
        dev, up = branches.allocate("o" * 39 + "/x", "b" * 250,
                                    123456789, {branches.base_name("o" * 39 + "/x", "b" * 250)})
        self.assertTrue(up.endswith("-123456789"))
        self.assertLessEqual(len(up), branches.NAME_MAX)
        self.assertIsNone(branches.problem({"head_ref": dev, "upstream_ref": up,
                                            "base_ref": branches.base_of(up)}))

    def test_a_name_another_contribution_of_the_fork_holds_takes_the_issue_number(self):
        held = {"riscv64-example-org-dev", "riscv64-example-org"}
        self.assertEqual(branches.allocate(UP, None, 6, held),
                         ("riscv64-example-org-6-dev", "riscv64-example-org-6"))
        # The development name alone held is enough: a target branch named
        # `dev` makes the upstream name of one request the development name
        # of another.
        held = {branches.allocate(UP, "dev", 7, set())[1]}
        self.assertEqual(held, {"riscv64-example-org-dev"})
        self.assertEqual(branches.allocate(UP, None, 6, held)[1], "riscv64-example-org-6")

    def test_no_name_collides_with_the_legacy_refs_or_another_allocated_name(self):
        names = set(LEGACY)
        for upstream, target, issue in (("example-org/widget", None, 6), ("example-org/widget", None, 7),
                                        ("example-org/widget", "dev", 8), ("sample-dev/widget", None, 9),
                                        ("sample-dev/widget", "feature/x", 10),
                                        ("Example-Org/widget", None, 11)):
            dev, up = branches.allocate(upstream, target, issue, names)
            for new in (dev, up):
                self.assertNotIn("/", new)
                for old in names:
                    self.assertFalse(collides(new, old), (new, old))
            names |= {dev, up}

    def test_the_held_names_of_a_fork(self):
        other = contribution(contribution_id="sample-dev--widget/3")
        other["fork"] = dict(other["fork"], name=FORK.upper())
        unrelated = contribution(contribution_id="x--y/1")
        unrelated["fork"] = dict(unrelated["fork"], head_ref="riscv64-x-dev", upstream_ref="riscv64-x")
        op = {"kind": "fork_provision", "contribution_id": "z--widget/4", "status": "applying",
              "target": {"repository": FORK, "ref": "riscv64-z-dev"}}
        closed = dict(op, contribution_id="z--widget/5", status="failed",
                      target={"repository": FORK, "ref": "riscv64-w-dev"})
        own = dict(op, contribution_id="example-org--widget/6",
                   target={"repository": FORK, "ref": "riscv64-example-org-dev"})
        self.assertEqual(branches.held_on_fork(FORK, "example-org--widget/6", [other, unrelated],
                                               [op, closed, own], recovery.OPEN),
                         {"riscv64-dev", "riscv64", "main", "riscv64-z-dev", "riscv64-z",
                          "riscv64-z-base"})

    def test_a_record_with_a_fork_keeps_its_branches(self):
        rec = contribution()
        self.assertEqual(branches.allocate_for(rec, set()), LEGACY)
        self.assertEqual(branches.allowed_dev_refs(rec), ("riscv64-dev",))

    def test_the_request_names_the_target_branch(self):
        rec = load("example-org--widget--6.json")
        self.assertEqual(branches.allowed_dev_refs(rec),
                         ("riscv64-example-org-dev", "riscv64-example-org-6-dev"))
        rec["tracking_issue"]["description"] = form("feature/awesome")
        self.assertEqual(branches.allowed_dev_refs(rec)[0],
                         "riscv64-example-org-feature-awesome-dev")

    def test_a_pair_is_the_upstream_name_and_dev(self):
        self.assertIsNone(branches.problem({"head_ref": "riscv64-dev", "upstream_ref": "riscv64",
                                            "base_ref": "main"}))
        self.assertIsNotNone(branches.problem({"head_ref": "riscv64-dev"}))
        self.assertIsNotNone(branches.problem({"head_ref": "riscv64-x-dev", "upstream_ref": "riscv64"}))
        self.assertIsNotNone(branches.problem({"head_ref": "a/b-dev", "upstream_ref": "a/b"}))
        self.assertEqual(branches.upstream_of("riscv64-a-dev"), "riscv64-a")
        self.assertIsNone(branches.upstream_of("riscv64"))

class UpstreamApi:
    """The upstream as the API returns it: a repository that is the root of
    its fork network."""

    def get(self, path):
        assert path == f"/repos/{UP}", path
        return {"id": UP_ID, "full_name": UP}


class TestNetwork(unittest.TestCase):
    def test_a_fork_of_the_network_is_in_the_upstream_network(self):
        api = UpstreamApi()
        upstream = {"repository_id": UP_ID, "full_name": UP}
        repo = {"id": FORK_ID, "parent_id": OTHER_ID, "source_id": UP_ID}
        self.assertTrue(collect.in_upstream_network(api, repo, upstream))
        self.assertTrue(collect.in_upstream_network(api, dict(repo, parent_id=UP_ID, source_id=None),
                                                    upstream))
        self.assertFalse(collect.in_upstream_network(api, dict(repo, source_id=5), upstream))
        self.assertFalse(collect.in_upstream_network(api, dict(repo, parent_id=None), upstream))


def shared_record(phase="development", **over):
    rec = contribution(phase=phase, **over)
    rec["fork"] = dict(rec["fork"], head_ref="riscv64-example-dev", upstream_ref="riscv64-example",
                       base_ref="riscv64-example-base")
    return rec


class TestConsumersReadTheRecord(unittest.TestCase):
    def test_the_work_ref_and_the_publication_check(self):
        rec = shared_record()
        self.assertEqual(lifecycle.work_ref(rec), "riscv64-example-dev")
        self.assertEqual(lifecycle.work_ref(shared_record("upstream_review", activity="idle")),
                         "riscv64-example")
        rec["active_task"] = None
        why = lifecycle.publication_check(rec, expected_revision=rec["revision"], expected_head=SHA_A,
                                          observed_head=SHA_A, ref="riscv64-dev",
                                          repository=rec["fork"]["name"], expected_generation=0,
                                          task_key="k")
        self.assertIn("is not 'riscv64-example-dev'", why)
        broken = dict(rec, fork=dict(rec["fork"], upstream_ref="riscv64"))
        self.assertIn("is not the upstream branch", lifecycle.publication_check(
            broken, expected_revision=rec["revision"], expected_head=SHA_A, observed_head=SHA_A,
            ref="riscv64-example-dev", repository=rec["fork"]["name"], expected_generation=0,
            task_key="k"))

    def test_the_task_names_the_record_branch(self):
        rec = shared_record(phase="development", activity="fix_needed")
        self.assertEqual(lifecycle.work_ref(rec), "riscv64-example-dev")
        planning = contribution(phase="planning", activity="idle", fork=None)
        self.assertIsNone(lifecycle.work_ref(planning))

    def test_the_observation_watches_the_record_branches(self):
        self.assertEqual(observe_ci.watched_ref(shared_record()), "riscv64-example-dev")
        self.assertEqual(observe_ci.watched_ref(shared_record("upstream_review", activity="idle")),
                         "riscv64-example")
        self.assertEqual(observe_ci.watched_ref(shared_record("handoff", activity="waiting_ci")),
                         "riscv64-example")

    def test_the_ci_rerun_targets_the_record_branches(self):
        rec = shared_record()
        self.assertEqual(ci_rerun.target_ref(rec, SHA_A), "riscv64-example-dev")
        handoff_rec = shared_record("handoff", activity="waiting_ci", clean_head_sha=SHA_B)
        self.assertEqual(ci_rerun.target_ref(handoff_rec, SHA_B), "riscv64-example")
        op = ci_rerun.operation(rec, SHA_A, [{"run_id": 1, "from_attempt": 1}], ["r"],
                                policy(), NOW)
        self.assertEqual(op["target"]["ref"], "riscv64-example-dev")

    def test_the_handoff_reads_the_upstream_branch(self):
        rec = shared_record("handoff", activity="waiting_upstream_pr", clean_head_sha=SHA_B)
        pr = {"state": "open", "base_repository_id": 1, "base_ref": "main", "head_repository_id": 2,
              "head_ref": "riscv64", "head_sha": SHA_B, "user": {"type": "User", "id": 1}, "number": 4}
        self.assertIn("not 'riscv64-example'", handoff.pull_mismatch(rec, pr, [1]))
        self.assertIsNone(handoff.pull_mismatch(rec, dict(pr, head_ref="riscv64-example"), [1]))
        self.assertTrue(handoff.compare_url(rec).endswith("...riseproject-upstreaming:riscv64-example"))

        class Api:
            def __init__(self):
                self.paths = []

            def get(self, path):
                self.paths.append(path)
                if "/branches/" in path:
                    return {"name": path.rsplit("/", 1)[1],
                            "commit": {"sha": SHA_A, "commit": {"tree": {"sha": SHA_C}}, "parents": []}}
                return []
        api = Api()
        self.assertIsNone(handoff.upstream_branch_blocked(api, rec))
        self.assertTrue(any(p.endswith("/branches/riscv64-example-dev") for p in api.paths))
        self.assertTrue(any("riscv64-example" in p and "pulls" in p for p in api.paths))

    def test_the_engine_guard_takes_the_record_upstream_branch(self):
        rec = shared_record("upstream_review", activity="idle")
        rec["upstream_pr"] = {"id": 1, "number": 4, "url": "u", "head_repository_id": 2,
                              "head_ref": "riscv64", "head_sha": SHA_B, "base_ref": "main",
                              "registered_by": {"id": 1, "login": "o"}}
        ctx = engine.Context(record=rec, state=engine.state_key(rec), policy=policy(), now=NOW)
        guard = engine._upstream_pr_on_controlled_ref
        self.assertIsNotNone(guard(ctx))
        rec["upstream_pr"]["head_ref"] = "riscv64-example"
        self.assertIsNone(guard(ctx))

    def test_the_development_pr_targets_the_record_branch(self):
        rec = shared_record("development", activity="waiting_ci")
        op = {"kind": "dev_pr_update", "revision": rec["revision"],
              "target": {"repository": rec["fork"]["name"], "repository_id": 2,
                         "ref": "riscv64-dev", "base_sha": SHA_C, "expected_head": SHA_A}}
        self.assertIsNotNone(dev_pr.intent_problem(rec, op))
        op["target"]["ref"] = "riscv64-example-dev"
        self.assertIsNone(dev_pr.intent_problem(rec, op))

    def test_the_publisher_leases_any_record_branch_and_creates_only_for_the_handoff(self):
        self.assertEqual(publisher.lease_refspec(SHA_A, SHA_B, "riscv64-example-dev")[1],
                         f"{SHA_A}:refs/heads/riscv64-example-dev")
        with self.assertRaises(ValueError):
            publisher.lease_refspec(SHA_A, None, "riscv64-example")
        self.assertEqual(publisher.lease_refspec(SHA_A, None, "riscv64-example", create=True)[0],
                         "--force-with-lease=refs/heads/riscv64-example:")
        with self.assertRaises(ValueError):
            publisher.lease_refspec(SHA_A, SHA_B, "refs/heads/x")
        # A base branch is written by provisioning only, never published.
        for ref in ("riscv64-example-base", "main"):
            with self.subTest(ref=ref), self.assertRaises(ValueError):
                publisher.lease_refspec(SHA_A, SHA_B, ref)
            with self.subTest(ref=ref), self.assertRaises(ValueError):
                publisher.lease_refspec(SHA_A, None, ref, create=True)

    def test_the_development_pr_is_compared_with_the_record_base(self):
        rec = shared_record("development", activity="waiting_ci")

        class Api:
            def __init__(self, base):
                self.base = base

            def get(self, path):
                return {"number": 1, "state": "open", "head": {"ref": "riscv64-example-dev",
                                                               "repo": {"id": 2}},
                        "base": {"ref": self.base}}
        self.assertIsNone(collect.development_pull_problem(Api("riscv64-example-base"), rec))
        self.assertIn("targets 'main'", collect.development_pull_problem(Api("main"), rec))

    def test_the_published_head_is_read_on_the_record_branch(self):
        op = {"status": "confirmed", "kind": "branch_update", "target": {"ref": "riscv64-example"},
              "proposed": {"commit": SHA_A}}
        self.assertEqual(reconcile.published_head({"operation": op}, "riscv64-example"), SHA_A)
        with self.assertRaises(lifecycle.TransitionError):
            reconcile.published_head({"operation": op}, "riscv64")

    def test_the_record_shape_is_checked(self):
        rec = shared_record()
        self.assertIsNone(reconcile.development_branch_problem(rec))
        rec["fork"]["head_ref"] = "riscv64-dev"
        self.assertIn("no row of the table handles it", reconcile.development_branch_problem(rec))

    def test_the_schema_admits_allocated_names_only(self):
        rec = shared_record()
        schemas.validate("contribution", rec)
        for bad in ({"head_ref": "Riscv64-dev"}, {"upstream_ref": "a/b"}, {"head_ref": "riscv64"}):
            with self.subTest(bad=bad), self.assertRaises(schemas.SchemaError):
                schemas.validate("contribution", dict(rec, fork=dict(rec["fork"], **bad)))
        for field in ("upstream_ref", "base_ref"):
            legacy = copy.deepcopy(rec)
            del legacy["fork"][field]
            with self.subTest(missing=field), self.assertRaises(schemas.SchemaError):
                schemas.validate("contribution", legacy)
        # An upstream branch never ends in `-base`.
        with self.assertRaises(schemas.SchemaError):
            schemas.validate("contribution", dict(rec, fork=dict(
                rec["fork"], upstream_ref="riscv64-x-base", head_ref="riscv64-x-base-dev")))
        # A base branch of the shape of the contribution's names is its own.
        self.assertIsNone(branches.problem(rec["fork"]))
        self.assertIsNone(branches.problem(dict(rec["fork"], base_ref="main")))
        self.assertIsNotNone(branches.problem(dict(rec["fork"], base_ref="riscv64-other-base")))
        self.assertIsNotNone(branches.problem(dict(rec["fork"], base_ref=None)))


class TestLegacyBranchMigration(unittest.TestCase):
    def test_a_legacy_fork_gets_its_explicit_upstream_branch(self):
        rec = contribution()
        del rec["fork"]["upstream_ref"]
        del rec["fork"]["base_ref"]
        rec["upstream"]["base_ref"] = "master"
        self.assertTrue(state.needs_field_migration(rec))
        new, event = state.migrate_record_fields(rec, now=NOW)
        self.assertEqual((new["fork"]["head_ref"], new["fork"]["upstream_ref"]), LEGACY)
        # Its development PR keeps the base it was opened against.
        self.assertEqual(new["fork"]["base_ref"], "master")
        self.assertEqual(event["details"]["added"], ["fork.upstream_ref", "fork.base_ref"])
        self.assertEqual({k for k in new if new[k] != rec[k]} - {"updated_at"}, {"fork"})

    def test_another_legacy_development_branch_fails_closed(self):
        rec = contribution()
        del rec["fork"]["upstream_ref"]
        rec["fork"]["head_ref"] = "riscv64"
        with self.assertRaises(state.StateError):
            state.migrate_record_fields(rec, now=NOW)

    def test_the_committed_records_keep_their_branches(self):
        # The records as committed at 9d13725, frozen: the live `.state` moves on.
        frozen = Path(__file__).parent / "fixtures/live-branch-records"
        for name in ("sample-dev--widget--3.json", "closeio--ciso8601--1.json"):
            with self.subTest(name=name):
                rec = json.loads((frozen / name).read_text())
                view = state.migrated_view("contributions", rec)
                self.assertEqual((view["fork"]["head_ref"], view["fork"]["upstream_ref"]), LEGACY)
                self.assertEqual(view["fork"]["base_ref"], rec["upstream"]["base_ref"])
                self.assertEqual({k for k in view if view[k] != rec[k]} - {"updated_at"}, {"fork"})


if __name__ == "__main__":
    unittest.main()
