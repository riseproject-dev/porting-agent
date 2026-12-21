# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Every link in a comment the pipeline posts is a Markdown link with a short
readable text: no bare URL, no autolink."""
import copy
import json
import re
import unittest
from pathlib import Path

from pipeline import (
    command_feedback,
    commands,
    comment_links,
    dev_pr,
    handoff,
    lifecycle,
    status_ledger,
)
from scripts import plan_comment, review_loop, review_response
from tests.helpers import NOW, SHA_A, awaiting_submission, contribution
from tests.test_plan_gate import ISSUE_URL, plan
from tests.test_plan_gate import task as plan_task

LEDGER = Path(__file__).parent / "fixtures/live-ledger"  # the live state at 9d13725, frozen
RUN = "https://github.com/riseproject-dev/porting-agent/actions/runs/1"


def bare_urls(text: str) -> list[str]:
    """The URLs of ``text`` outside a fenced block, a Markdown link target,
    and an HTML comment."""
    kept, fence = [], None
    for line in text.split("\n"):
        mark = re.match(r"^\s*(`{3,}|~{3,})", line)
        if fence is None and mark:
            fence = mark.group(1)
        elif fence is not None:
            if mark and mark.group(1)[0] == fence[0] and len(mark.group(1)) >= len(fence):
                fence = None
        else:
            kept.append(line)
    body = "\n".join(kept)
    body = re.sub(r"\]\([^)\s]*\)", "]()", body)
    body = re.sub(r"<!--.*?-->", "", body, flags=re.S)
    return re.findall(r"https?://\S+", body)


class TestLinks(unittest.TestCase):
    def check(self, name, text):
        with self.subTest(comment=name):
            self.assertEqual(bare_urls(text), [], text)
            self.assertIn("](", text) if name in self.WITH_LINKS else None

    WITH_LINKS = {"plan", "ledger package", "package", "dev pr"}

    def test_the_helper_finds_what_it_should(self):
        self.assertEqual(bare_urls("see https://a.example/x"), ["https://a.example/x"])
        self.assertEqual(bare_urls("[a](https://a.example/x)\n```\nhttps://b.example\n```"), [])
        self.assertEqual(comment_links.linkify("see https://github.com/o/r/pull/4."),
                         "see [o/r#4](https://github.com/o/r/pull/4).")
        self.assertEqual(comment_links.linkify("`https://a.example` and [x](https://b.example)"),
                         "`https://a.example` and [x](https://b.example)")

    def test_the_plan_comment(self):
        value = plan()
        value["history"] = [{"url": "https://github.com/o/r/pull/45", "outcome": "rejected",
                             "reviewers": [], "review_urls": [],
                             "decision": "riscv64 row rejected, see https://example.org/thread/9."}]
        value["research"]["documentation"]["sources"].append(
            {"url": "https://github.com/o/r/blob/main/CONTRIBUTING.md", "finding": "Read it fully."})
        value["summary"] += " Details at https://github.com/o/r/issues/3 too."
        task = plan_task(); task["tracking_issue"] = 12
        result = {"run_id": "4242", "artifact_id": 42, "digest": "sha256:" + "0" * 64}
        body = plan_comment.render(value, task, result)
        self.check("plan", body)
        self.assertIn("[o/r#45](https://github.com/o/r/pull/45)", body)
        self.assertIn("[CONTRIBUTING.md](https://github.com/o/r/blob/main/CONTRIBUTING.md)", body)
        self.assertIn("[report](", body)
        self.assertIn(f"[{comment_links.label(ISSUE_URL)}]({ISSUE_URL})", body)

    def test_the_status_entries_and_reminders(self):
        events = sorted((LEDGER / "events").glob("*/*.json"))
        seen = 0
        for cid_file in sorted({p.parent.name for p in events}):
            own = [json.loads(p.read_text()) for p in events if p.parent.name == cid_file]
            committed = json.loads((LEDGER / "contributions" / f"{cid_file}.json").read_text())
            record = committed
            for event, (source, target) in zip(sorted(own, key=lambda e: e["sequence"]),
                                               status_ledger.event_states(own)):
                if not status_ledger.notifies(event, source, target):
                    continue
                shaped = dict(record, pending_human_action=None, paused=False)
                to_state = (event.get("details") or {}).get("to_state")
                if to_state in lifecycle.LIFECYCLE:
                    shaped["phase"], shaped["activity"] = to_state.split(".", 1)
                self.check(f"ledger {cid_file} {event['sequence']}",
                           status_ledger.render(event, shaped, RUN))
                seen += 1
        self.assertGreater(seen, 10)
        body = status_ledger.render(
            self.package_event(), awaiting_submission(phase="handoff", activity="waiting_upstream_pr"), RUN)
        self.assertIn("[submission package](https://github.com/", body)
        self.check("ledger package", body)

    def package_event(self):
        # The package comment is the entry of the wait; its reminders link it.
        record = awaiting_submission(phase="handoff", activity="waiting_upstream_pr")
        event = lifecycle._event(record, record, "record_reminder", "tick", "reminder-1", NOW, False)
        event["sequence"] = 3
        event.setdefault("details", {}).update(package_url="https://github.com/riseproject-dev/porting-agent/issues/3#issuecomment-1",
                                bound_to={"head": SHA_A}, verb="record_reminder",
                                from_state="handoff.waiting_upstream_pr",
                                to_state="handoff.waiting_upstream_pr")
        return event

    def test_the_command_replies_and_intake_reasons(self):
        for reason in (commands.PARKED_RESUME, commands.RETIRED["restart"], "missing fields: revision",
                       "already paused", "not paused", commands.ENDED_RESUME):
            receipt = {"comment_id": 4, "actor": {"login": "sample-dev"}, "reason": reason,
                       "verb": "resume", "revision": 3}
            self.check("command reply", command_feedback.render(
                receipt, {"body": '/upstreaming resume revision=3 reason="r"', "user": {"login": "sample-dev"}}))
        for reason in ("edited after use; the first decision stands, post a new command",
                       "the project is parked; a new request cannot restart it",
                       "a RISE contributor must accept this request"):
            self.check("intake", reason)

    def test_the_review_loop_and_the_replies(self):
        report = json.loads((LEDGER / "evidence/report-sample-dev--widget--3-r14-45815879781.json").read_text())
        loop = copy.deepcopy(report["data"]["report"]["review_loop"])
        self.check("review loop", review_loop.comment_body(loop, SHA_A))
        item = review_response.Feedback(20, "inline", "maintainer")
        text = review_response.response_body(
            item, "Done, see https://github.com/o/r/pull/9 and (https://example.org/a).", SHA_A)
        self.check("review reply", text)
        self.assertIn("[o/r#9](https://github.com/o/r/pull/9)", text)

    def test_the_development_pr_and_the_submission_package(self):
        record = contribution(plan_evidence_id="plan-1")
        body = dev_pr.body(record, SHA_A)
        self.assertIn(dev_pr.marker(record, SHA_A), body)
        self.check("dev pr", body)
        self.assertIn("[`riseproject-dev/porting-agent#12`](https://github.com/riseproject-dev/porting-agent/issues/12)", body)
        from tests import test_handoff as th
        world = th.through(th.PACKAGE_STATE)
        rec = world.record
        with world.patched():
            inputs = handoff.package_inputs(world.evidence, rec, world.gh)
        long = dict(inputs["review"], data=dict(inputs["review"]["data"],
                                                body=("word " * 15 + "\n") * 400))
        for over in ({}, {"review": long}):
            package = handoff.build_package(rec, **{**inputs, **over})
            self.check("package", package["comment"])
            self.assertIn("[commit ", package["comment"])


class TestQuietMentions(unittest.TestCase):
    """A comment names a person without notifying them: every bare GitHub
    mention is put in a code span."""

    def test_a_bare_mention_becomes_a_code_span(self):
        quiet = comment_links.quiet_mentions
        self.assertEqual(quiet("People: Cosimo Lupo (@anthrotype), Eugene (@eustas)."),
                         "People: Cosimo Lupo (`@anthrotype`), Eugene (`@eustas`).")
        self.assertEqual(quiet("@org/team-a reviews"), "`@org/team-a` reviews")
        self.assertEqual(quiet("[@x](https://e.example/@y)"), "[`@x`](https://e.example/@y)")

    def test_what_is_not_a_bare_mention_is_left_alone(self):
        quiet = comment_links.quiet_mentions
        for text in ("already `@x` here", "mail a@b.example", "`actions/checkout@v4` and actions/checkout@v4",
                     "<!-- @x -->", "```\n@inside\n```"):
            self.assertEqual(quiet(text), text)
        self.assertEqual(quiet("```\n@inside\n```\n@after"), "```\n@inside\n```\n`@after`")


class TestLinkedReferences(unittest.TestCase):
    """A GitHub reference stays a code span, so it links, notifies and
    cross-references nothing on its own, and the code span links to its page
    so a reader can open it."""

    def test_a_reference_is_a_linked_code_span(self):
        refs = comment_links.link_references
        self.assertEqual(
            refs("Open PR `google/brotli#1636` and issue `#1637`; PR #669, see o/r#3.", "google/brotli"),
            "Open PR [`google/brotli#1636`](https://github.com/google/brotli/issues/1636) and issue "
            "[`google/brotli#1637`](https://github.com/google/brotli/issues/1637); PR "
            "[`google/brotli#669`](https://github.com/google/brotli/issues/669), see "
            "[`o/r#3`](https://github.com/o/r/issues/3).")
        self.assertEqual(refs("by `@eustas` at `o/r@0123abc`"),
                         "by [`@eustas`](https://github.com/eustas) at "
                         "[`o/r@0123abc`](https://github.com/o/r/commit/0123abc)")

    def test_what_is_not_a_reference_is_left_alone(self):
        refs = comment_links.link_references
        for text in ("`actions/checkout@3d3c42e5aac5 (v7.0.1)`", "`actions/checkout@v4`", "`@types/node`",
                     "[`o/r#1`](https://github.com/o/r/pull/1)", "[o/r#1](https://github.com/o/r/pull/1)",
                     "<!-- upstreaming-ledger:o--r/8:20 -->", "## Heading", "&#64;x", "``@x``",
                     "https://github.com/o/r/pull/1#issuecomment-2", "```\n`o/r#1` #2\n```"):
            self.assertEqual(refs(text, "o/r"), text)
        # Without a repository, `#N` names no page, and a bare one is put in
        # a code span so that GitHub links it nowhere.
        self.assertEqual(refs("`#5` and #5"), "`#5` and `#5`")

    def test_an_issue_or_pull_request_is_named_in_full(self):
        refs = comment_links.link_references
        # A link whose text is only the number takes the full name of its page.
        self.assertEqual(refs("PR [#4](https://github.com/f/r/pull/4) and [`#5`](https://github.com/u/r/issues/5)"),
                         "PR [`f/r#4`](https://github.com/f/r/pull/4) and "
                         "[`u/r#5`](https://github.com/u/r/issues/5)")
        # Any other text, or a page that is not an issue or pull request, is kept.
        for text in ("[the development PR](https://github.com/f/r/pull/4)",
                     "[#4](https://example.com/4)", "[#4](https://github.com/f/r/commit/4)"):
            self.assertEqual(refs(text, "o/r"), text)
        self.assertEqual(comment_links.issue_link("f/r", 4, "pull"),
                         "[`f/r#4`](https://github.com/f/r/pull/4)")


class TestLinkedEvidence(unittest.TestCase):
    """An evidence record the text names is linked to its page in the ledger."""

    ID = "review-483227586-93-7713154649"
    URL = ("https://github.com/riseproject-dev/porting-agent/blob/main/.state/evidence/"
           "review-483227586-93-7713154649.json")

    def test_a_named_record_is_a_linked_code_span(self):
        ev = comment_links.link_evidence
        linked = f"[`{self.ID}`]({self.URL})"
        self.assertEqual(ev(f"- [{self.ID}] Conversation comment.", {self.ID}),
                         f"- [{linked}] Conversation comment.")
        self.assertEqual(ev(f"See `{self.ID}`.", {self.ID}), f"See {linked}.")
        self.assertEqual(ev(f"({self.ID}), {self.ID}: done", {self.ID}),
                         f"({linked}), {linked}: done")

    def test_what_is_not_a_named_record_is_left_alone(self):
        ev = comment_links.link_evidence
        for text in (f"[{self.ID}](https://github.com/x)", f"<!-- {self.ID} -->",
                     f"https://github.com/o/r/{self.ID}", f"```\n{self.ID}\n```",
                     f"`{self.ID} and more`", f"{self.ID}-2", f"x-{self.ID}", f"{self.ID}.json",
                     "review-1-2-3", f"a/{self.ID}"):
            self.assertEqual(ev(text, {self.ID}), text)
        self.assertEqual(ev(self.ID, set()), self.ID)
