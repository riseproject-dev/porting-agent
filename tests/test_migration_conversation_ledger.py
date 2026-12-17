# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The one-shot migration to the conversation ledger: every steering record
and every history is rewritten in place, from a crawl of GitHub."""

from __future__ import annotations

import copy
import hashlib
import importlib
import json
import tempfile
import unittest
from pathlib import Path

import schemas
import state
import task_build
import task_history
from common import CONTROL_REPO, canonical_json
from tests.helpers import OWNER, policy
from tests.test_conversation import FORK, Api, comment, record

migration = importlib.import_module("migrations.conversation_ledger")

POLICY = policy()
NOW = "2026-12-17T00:00:00+00:00"
CID = record()["contribution_id"]
WORK = f"{CID}@g0.r4:development_repair"
HISTORY = task_history.evidence_id(WORK)
TASK = task_build.evidence_id(WORK)
STEERING = "steering-x-1"
RELAY = "review-1"
FULL = "Keep the QEMU topology, and " + "q" * 9000
CUT = FULL[:8000] + f" [truncated: {len(FULL) - 8000} more characters]"


def evidence(eid, kind, at, data, **fields):
    return {"schema_version": 1, "evidence_id": eid, "contribution_id": CID, "kind": kind,
            "policy_version": "p", "collected_at": at, "summary": "s", "data": data,
            **fields}


def old_item(source, ident, body, at, **fields):
    return {"source": source, "id": ident, "author": OWNER["login"], "author_id": OWNER["id"],
            "author_association": "OWNER", "authority": True, "created_at": at,
            "updated_at": at, "version": at, "body": body,
            "url": f"https://github.com/{CONTROL_REPO}/issues/"
                   f"{record()['tracking_issue']['number']}#c{ident}", **fields}


def stored():
    issue_at, inline_at = "2026-11-20T10:00:00Z", "2026-11-20T10:30:00Z"
    items = [old_item("tracking_issue_comment", 1, CUT, issue_at),
             old_item("tracking_issue_comment", 2, "Later deleted.", issue_at),
             old_item("development_pr_review_comment", 20, "Rename the job.", inline_at,
                      path="ci.yml", line=3, commit_id="a" * 40,
                      url=f"https://github.com/{FORK}/pull/5#discussion_r20")]
    relay = {"reviews": [], "conversation_comments": [],
             "comments": [{"id": 20, "reviewer": OWNER["login"], "body": "Rename the job."}]}
    history = {"work": {"dedupe_key": WORK, "task": "development_repair", "generation": 0,
                        "revision": 4},
               "notice": "n", "condensed": False, "omitted": {},
               "steering": [dict(items[0], seq=1, evidence_id=STEERING),
                            dict(items[1], seq=2, evidence_id=STEERING)],
               "timeline": [{"kind": "review_feedback", "evidence_id": RELAY, "seq": 1,
                             "at": "2026-11-20T13:00:00+00:00",
                             "items": [{"id": 20, "body": "(in the steering section)"}]},
                            dict(items[2], kind="comment", seq=2)],
               "sources": [RELAY, STEERING]}
    task = {"dedupe_key": WORK, "feedback_evidence_ids": [RELAY],
            "context": {"requested_at": "2026-11-20T13:30:00+00:00",
                        "history": {"evidence_id": HISTORY, "sha256": "0" * 64,
                                    "path": f".state/evidence/{HISTORY}.json"}}}
    return [
        evidence(STEERING, "human_steering", "2026-11-20T12:00:00+00:00",
                 {"items": items, "omitted": {}, "deferred": 0}),
        evidence(RELAY, "human_relay", "2026-11-20T13:00:00+00:00", relay),
        evidence(HISTORY, "work_history", "2026-11-20T14:00:00+00:00", history,
                 limitations=["n"]),
        evidence(TASK, "task", "2026-11-20T14:00:00+00:00", task),
    ]


def github():
    rec = record()
    issue = f"/repos/{CONTROL_REPO}/issues/{rec['tracking_issue']['number']}"
    return Api({
        # Comment 1 in full, 2 deleted, 3 never recorded (written before the
        # task), 4 written after it.
        f"{issue}/comments": [
            comment(1, OWNER, FULL, at="2026-11-20T10:00:00Z", association="OWNER"),
            comment(3, OWNER, "Also bump the image.", at="2026-11-20T11:00:00Z"),
            comment(4, OWNER, "Thanks.", at="2026-11-21T11:00:00Z")],
        f"/repos/{FORK}/pulls/5/comments": [{
            "id": 20, "user": OWNER, "body": "Rename the job.", "pull_request_review_id": 10,
            "in_reply_to_id": None, "commit_id": "a" * 40, "original_commit_id": "b" * 40,
            "path": "ci.yml", "line": 3, "diff_hunk": "@@ -1 +1 @@",
            "created_at": "2026-11-20T10:30:00Z", "updated_at": "2026-11-20T10:30:00Z"}]})


class TestMigration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        rec = record()
        (self.root / ".state/contributions").mkdir(parents=True)
        (self.root / ".state/evidence").mkdir(parents=True)
        path = self.root / state.record_path("contributions", rec)
        path.write_text(canonical_json(rec))
        for item in stored():
            (self.root / f".state/evidence/{item['evidence_id']}.json").write_text(
                canonical_json(item))

    def load(self, eid):
        return json.loads((self.root / f".state/evidence/{eid}.json").read_text())

    def all(self):
        return {p.stem: json.loads(p.read_text())
                for p in (self.root / ".state/evidence").glob("*.json")}

    def test_every_record_is_rewritten_in_place_from_the_crawl(self):
        before = set(self.all())
        written = migration.migrate(self.root, POLICY, now=NOW, api=github())
        after = self.all()
        # Nothing is deleted: every id stays valid.
        self.assertLessEqual(before, set(after))
        for value in after.values():
            schemas.validate("evidence", value)
        self.assertIn(f".state/evidence/{STEERING}.json", written)
        steering = self.load(STEERING)
        self.assertEqual(steering["kind"], "conversation")
        items = {i["id"]: i for i in steering["data"]["items"]}
        # The cut body is whole again; the inline comment gains its review
        # and its lines.
        self.assertEqual(items[1]["body"], FULL)
        self.assertEqual((items[20]["review_id"], items[20]["diff_hunk"],
                          items[20]["original_commit_id"]), (10, "@@ -1 +1 @@", "b" * 40))
        self.assertEqual(items[1]["trust"], "authority")
        # What was never recorded, and the deletion, are one new record.
        [new] = [v for k, v in after.items() if k not in before]
        self.assertEqual(new["kind"], "conversation")
        found = {(i["kind"], i["id"], bool(i.get("deleted"))) for i in new["data"]["items"]}
        self.assertTrue({("comment", 3, False), ("comment", 4, False),
                         ("comment", 2, True)} <= found)
        # The history holds what existed when its task was requested.
        history = self.load(HISTORY)["data"]
        self.assertEqual(history["schema_version"], task_history.SCHEMA_VERSION)
        comments = {(i["kind"], i["id"]): i for i in history["conversation"]}
        self.assertIn(("comment", 3), comments)
        self.assertNotIn(("comment", 4), comments)
        self.assertFalse(any(i.get("deleted") for i in history["conversation"]))
        # What its task did not receive: never recorded, or cut.
        self.assertIs(comments[("comment", 3)]["delivered"], False)
        self.assertIs(comments[("comment", 1)]["delivered"], False)
        self.assertNotIn("delivered", comments[("comment", 2)])
        self.assertNotIn("delivered", comments[("review_comment", 20)])
        self.assertEqual(comments[("review_comment", 20)]["thread"], 20)
        [feedback] = history["feedback"]
        self.assertEqual(feedback["items"], [{"kind": "review_comment", "id": 20,
                                              "place": "development_pr",
                                              "version": "2026-11-20T10:30:00Z"}])
        self.assertEqual([t["kind"] for t in history["timeline"]], ["review_feedback"])
        for eid in history["sources"]:
            self.assertIn(eid, after)
        # The task file names the new digest of its history.
        digest = hashlib.sha256(
            (self.root / f".state/evidence/{HISTORY}.json").read_bytes()).hexdigest()
        self.assertEqual(self.load(TASK)["data"]["context"]["history"]["sha256"], digest)
        # A second run finds nothing to do.
        self.assertEqual(migration.migrate(self.root, POLICY, now=NOW, api=github()), [])

    def test_offline_it_rewrites_what_the_checkout_holds(self):
        written = migration.migrate(self.root, POLICY, now=NOW, api=None)
        self.assertEqual(sorted(written), sorted(
            f".state/evidence/{eid}.json" for eid in (STEERING, HISTORY, TASK)))
        for value in self.all().values():
            schemas.validate("evidence", value)
        items = {i["id"]: i for i in self.load(STEERING)["data"]["items"]}
        self.assertEqual(items[1]["body"], CUT)
        self.assertIsNone(items[20]["review_id"])

    def test_an_item_recorded_before_trust_levels_keeps_its_trust(self):
        self.assertEqual(migration._trust({"authority": True, "author_association": "NONE"})[0],
                         "authority")
        self.assertEqual(migration._trust({"authority": False,
                                           "author_association": "MEMBER"})[0],
                         "untrusted_upstream_maintainer")
        kept = copy.deepcopy(old_item("upstream_pr_comment", 5, "b", "2026-11-20T10:00:00Z",
                                      trust="untrusted_bot", authority=False))
        self.assertEqual(migration._trust(kept)[0], "untrusted_bot")


if __name__ == "__main__":
    unittest.main()
