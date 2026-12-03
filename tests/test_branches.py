# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Every contribution has a fork of its own with the same two branches,
`riscv64-dev` and `riscv64`, named in ``branches``; the development PR is
`riscv64-dev` into the fork's branch named like the upstream base, and no
automated writer writes any other branch."""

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
import provisioning
import publisher
import reconcile
import schemas
import state
from tests.helpers import NOW, SHA_A, SHA_B, SHA_C, contribution, policy


def record(phase: str = "development", **over) -> dict:
    over.setdefault("activity", "waiting_ci")
    rec = contribution(phase=phase, **over)
    rec["fork"]["head_sha"] = SHA_A
    rec["upstream"]["base_sha"] = SHA_C
    return rec


class TestNames(unittest.TestCase):
    def test_only_the_two_branches_are_written(self):
        self.assertEqual((branches.DEV_REF, branches.UPSTREAM_REF), ("riscv64-dev", "riscv64"))
        for name in ("riscv64-dev", "riscv64"):
            self.assertTrue(branches.valid(name))
        for name in ("main", "master", "riscv64-example-dev", "riscv64-example-base",
                     "refs/heads/riscv64", "Riscv64-dev", None, ""):
            with self.subTest(name=name):
                self.assertFalse(branches.valid(name))

    def test_the_record_develops_on_riscv64_dev(self):
        self.assertIsNone(branches.problem({"head_ref": "riscv64-dev"}))
        for head in ("riscv64", "riscv64-example-dev", None):
            with self.subTest(head=head):
                self.assertIn("not 'riscv64-dev'", branches.problem({"head_ref": head}))


class TestConsumers(unittest.TestCase):
    def test_the_work_ref_and_the_publication_check(self):
        rec = record()
        self.assertEqual(lifecycle.work_ref(rec), "riscv64-dev")
        self.assertEqual(lifecycle.work_ref(record("upstream_review", activity="idle")), "riscv64")
        rec["active_task"] = None
        other = dict(rec, fork=dict(rec["fork"], head_ref="riscv64-example-dev"))
        self.assertIn("development branch is not 'riscv64-dev'", lifecycle.publication_check(
            other, expected_revision=rec["revision"], expected_head=SHA_A, observed_head=SHA_A,
            ref="riscv64-dev", repository=rec["fork"]["name"], expected_generation=0,
            task_key="k"))
        self.assertIn("ref 'main' is not 'riscv64-dev'", lifecycle.publication_check(
            rec, expected_revision=rec["revision"], expected_head=SHA_A, observed_head=SHA_A,
            ref="main", repository=rec["fork"]["name"], expected_generation=0, task_key="k"))

    def test_the_observation_and_the_ci_rerun_read_the_two_branches(self):
        self.assertEqual(observe_ci.watched_ref(record()), "riscv64-dev")
        handoff_rec = record("handoff", activity="preparing", submission_rewrite_id="rewrite-1",
                             clean_head_sha=SHA_B)
        self.assertEqual(lifecycle.submission_step(handoff_rec), lifecycle.STEP_TESTS)
        self.assertEqual(observe_ci.watched_ref(handoff_rec), "riscv64")
        # Before the clean head exists and once its tests passed, nothing of
        # `riscv64` is observed for the record.
        for other in (record("handoff", activity="preparing"),
                      dict(handoff_rec, clean_head_ci_evidence_id="ci-1-2-1")):
            self.assertEqual(observe_ci.watched_ref(other), "riscv64-dev")
        self.assertEqual(ci_rerun.target_ref(handoff_rec, SHA_B), "riscv64")
        self.assertEqual(ci_rerun.target_ref(record(), SHA_A), "riscv64-dev")
        # The rerun of interrupted CI is fenced by the head of the branch its
        # CI runs on: `riscv64-dev` in development.
        asked = record(ci_rerun=ci_rerun.recorded(SHA_A, [{"run_id": 1, "from_attempt": 1}]))
        self.assertEqual(ci_rerun.expected_head(asked, {}), SHA_A)
        read = []

        class Moved:
            def get(self, path):
                read.append(path)
                if "/branches/" in path or "/git/ref" in path:
                    raise collect.CollectError(f"GET {path}: HTTP 404")
                return {"id": 2, "full_name": asked["fork"]["name"], "fork": True,
                        "parent": {"id": 1}, "default_branch": "main"}

        def mint():
            raise AssertionError("a rerun on a branch that is gone mints no token")

        receipt = ci_rerun.rerun_interrupted(asked, {}, read_api=Moved(), mint=mint)
        self.assertEqual(receipt, {"status": "stale", "runs": []})
        self.assertTrue(any("riscv64-dev" in path for path in read), read)
        self.assertFalse(any(path.endswith("riscv64") for path in read), read)

    def test_the_upstream_pr_comes_from_riscv64(self):
        rec = record("handoff", activity="waiting_upstream_pr", clean_head_sha=SHA_B)
        pr = {"state": "open", "base_repository_id": 1, "base_ref": "main", "head_repository_id": 2,
              "head_ref": "riscv64-example", "head_sha": SHA_B, "user": {"type": "User", "id": 1},
              "number": 4}
        self.assertIn("not 'riscv64'", handoff.pull_mismatch(rec, pr, [1]))
        self.assertIsNone(handoff.pull_mismatch(rec, dict(pr, head_ref="riscv64"), [1]))
        self.assertTrue(handoff.compare_url(rec).endswith("...riseproject-upstreaming:riscv64"))
        review = record("upstream_review", activity="idle")
        review["upstream_pr"] = {"id": 1, "number": 4, "url": "u", "head_repository_id": 2,
                                 "head_ref": "riscv64-example", "head_sha": SHA_B,
                                 "base_ref": "main", "registered_by": {"id": 1, "login": "o"}}
        ctx = engine.Context(record=review, state=engine.state_key(review), policy=policy(), now=NOW)
        self.assertIsNotNone(engine._upstream_pr_on_controlled_ref(ctx))
        review["upstream_pr"]["head_ref"] = "riscv64"
        self.assertIsNone(engine._upstream_pr_on_controlled_ref(ctx))

    def test_the_development_pr_is_riscv64_dev_into_the_upstream_base(self):
        rec = record()
        repo = {"id": 2, "full_name": rec["fork"]["name"]}
        asked = []

        class Pulls:
            def get(self, path):
                asked.append(path)
                return []

        self.assertEqual(dev_pr._open_pulls(Pulls(), repo, "main"), [])
        self.assertIn("head=riseproject-upstreaming%3Ariscv64-dev&base=main", asked[0])
        # The read-back accepts only a PR of `riscv64-dev` into that base.
        prefix = dev_pr.marker_prefix(rec["contribution_id"])
        good = {"id": 7, "number": 1, "state": "open", "body": dev_pr.marker(rec, SHA_A),
                "head": {"sha": SHA_A, "ref": "riscv64-dev", "repo": {"id": 2}},
                "base": {"ref": "main"}}

        def read_back(pr):
            class One:
                def get(self, _path):
                    return pr
            return dev_pr._read_back(One(), repo, 1, head=SHA_A, base_ref="main", prefix=prefix)

        self.assertEqual(read_back(good), good)
        for other in (dict(good, head=dict(good["head"], ref="riscv64-example-dev")),
                      dict(good, head=dict(good["head"], ref="riscv64")),
                      dict(good, base={"ref": "riscv64-example-base"}),
                      dict(good, head=dict(good["head"], repo={"id": 3}))):
            with self.subTest(pr=other), self.assertRaises(dev_pr.DevPRError):
                read_back(other)

        class Api:
            def __init__(self, base):
                self.base = base

            def get(self, path):
                return {"number": 1, "state": "open",
                        "head": {"ref": "riscv64-dev", "repo": {"id": 2}},
                        "base": {"ref": self.base}}
        rec["fork"]["pr_number"] = 1
        self.assertIsNone(collect.development_pull_problem(Api("main"), rec))
        self.assertIn("targets 'riscv64-example-base'",
                      collect.development_pull_problem(Api("riscv64-example-base"), rec))

    def test_the_publisher_never_writes_a_branch_of_the_project(self):
        self.assertEqual(publisher.lease_refspec(SHA_A, SHA_B, "riscv64-dev")[1],
                         f"{SHA_A}:refs/heads/riscv64-dev")
        with self.assertRaises(ValueError):
            publisher.lease_refspec(SHA_A, None, "riscv64-dev")
        self.assertEqual(publisher.lease_refspec(SHA_A, None, "riscv64")[0],
                         "--force-with-lease=refs/heads/riscv64:")
        for ref in ("main", "master", "riscv64-example-base", "riscv64-example-dev"):
            with self.subTest(ref=ref), self.assertRaises(ValueError):
                publisher.lease_refspec(SHA_A, SHA_B, ref)
            with self.subTest(ref=ref), self.assertRaises(ValueError):
                publisher.lease_refspec(SHA_A, None, ref)


    def test_the_record_shape_is_checked(self):
        rec = record()
        self.assertIsNone(reconcile.development_branch_problem(rec))
        rec["fork"]["head_ref"] = "riscv64"
        self.assertIn("no row of the table handles it", reconcile.development_branch_problem(rec))


class TestForkClash(unittest.TestCase):
    def test_a_fork_of_another_repository_of_the_network_is_a_clash(self):
        plan = {"upstream_id": 1, "network_id": 1, "fork": "riseproject-upstreaming/widget",
                "fork_id": None}
        fork = {"id": 9, "fork": True, "full_name": "riseproject-upstreaming/widget",
                "parent": {"id": 5, "full_name": "sample-dev/widget"},
                "source": {"id": 1, "full_name": "example-org/widget"}}
        with self.assertRaises(provisioning.ProvisionError) as raised:
            provisioning.check_fork(fork, plan)
        self.assertEqual((raised.exception.failure, raised.exception.clash["case"]),
                         ("fork_mismatch", "same_network"))
        provisioning.check_fork(dict(fork, parent={"id": 1, "full_name": "example-org/widget"}),
                                plan)


class TestRetiredFields(unittest.TestCase):
    def test_the_branch_fields_of_a_shared_fork_are_removed(self):
        rec = contribution()
        rec["fork"].update(upstream_ref="riscv64", base_ref="main")
        self.assertTrue(state.needs_field_migration(rec))
        new, event = state.migrate_record_fields(rec, now=NOW)
        self.assertNotIn("upstream_ref", new["fork"])
        self.assertNotIn("base_ref", new["fork"])
        self.assertEqual(event["details"]["removed"], ["fork.upstream_ref", "fork.base_ref"])
        self.assertEqual({k for k in new if new[k] != rec[k]} - {"updated_at"}, {"fork"})
        schemas.validate("contribution", new)
        with self.assertRaises(schemas.SchemaError):
            schemas.validate("contribution", rec)

    def test_the_committed_records_keep_their_branches(self):
        # The records as committed at 9d13725, frozen: the live `.state` moves on.
        frozen = Path(__file__).parent / "fixtures/live-branch-records"
        for name in ("sample-dev--widget--3.json", "closeio--ciso8601--1.json"):
            with self.subTest(name=name):
                rec = json.loads((frozen / name).read_text())
                view = state.migrated_view("contributions", copy.deepcopy(rec))
                self.assertEqual(view["fork"]["head_ref"], "riscv64-dev")
                # Nothing but the field the record schema retired since, and
                # the counters of the budget the four retry counters
                # replaced, is changed: the branches are the committed ones.
                self.assertIsNone(rec.pop("active_operation_id"))
                self.assertEqual(view["budget"], engine.merged_budget(rec)[0])
                self.assertEqual({k: v for k, v in view.items() if k != "budget"},
                                 {k: v for k, v in rec.items() if k != "budget"})


if __name__ == "__main__":
    unittest.main()
