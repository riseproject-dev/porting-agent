# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""One-shot migration: the conversation ledger, and every history in its
format.

Comments and reviews were recorded as ``human_steering`` evidence, read only
when a task was allocated, from the newest five pages of each list, with
empty bodies left out, bodies cut at 8000 characters, no description of the
pull requests, none of their timeline events, and few fields of an inline
comment. Every history carried that text split in two (``steering`` and
``comment`` entries). The pipeline now records everything as
``conversation`` evidence (``conversation.py``), and a history holds one
``conversation`` list (``task_history``, ``schemas/work_history.schema.json``).

For every contribution, terminal ones included, this migration:

* crawls GitHub (``conversation.read``, read only, every page of every list
  of the tracking issue, the development PR and the upstream PR);
* rewrites every ``human_steering`` record in place, under the same id, as a
  ``conversation`` record of the same items: each item takes the fields the
  crawl gives for the same version (the full body of one that was cut, the
  type of its author, the review and the lines an inline comment belongs
  to), and keeps the trust it was recorded with;
* records what the crawl found that was never recorded, and a deleted
  version of every recorded item the crawl no longer finds, as one new
  ``conversation`` record;
* rewrites every ``work_history`` record in place into the current format,
  holding every version that existed when its task was requested, with
  ``delivered`` false on what the task did not receive (what the crawl found
  that was never recorded, and a body that was cut);
* writes the new digest of each rewritten history into the task file that
  names it (``context.history.sha256``); a run already launched fetched both
  at the commit pinned in its dispatch, where the earlier files remain.

Nothing is deleted, so every evidence id stays valid. Nothing is written to
GitHub. The migration job runs this file once and removes it in the commit
that publishes what it wrote (``migrate``).
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import collect
import conversation
import schemas
import state
import task_build
import task_history
from common import canonical_json

MIGRATION = "conversation-ledger"
# The source of an item of the earlier format, as a place and a kind.
SOURCES = {
    "tracking_issue_description": ("tracking_issue", "description"),
    "tracking_issue_comment": ("tracking_issue", "comment"),
    "development_pr_review": ("development_pr", "review"),
    "development_pr_review_comment": ("development_pr", "review_comment"),
    "development_pr_comment": ("development_pr", "comment"),
    "upstream_pr_review": ("upstream_pr", "review"),
    "upstream_pr_review_comment": ("upstream_pr", "review_comment"),
    "upstream_pr_comment": ("upstream_pr", "comment"),
}
# The timeline entries of the earlier format that were comments: they are
# items of the conversation now.
COMMENT_ENTRIES = ("comment", "unverified_edit", "upstream_feedback")
# The fields of an inline comment that do not change when its body is
# edited, taken from the crawl for a version it no longer returns.
STRUCTURAL = ("review_id", "original_commit_id", "original_line", "start_line",
              "original_start_line", "side", "start_side", "subject_type", "diff_hunk",
              "position", "original_position")
_TRUNCATED = re.compile(r" \[truncated: [0-9]+ more characters\]$")
_WHERE = re.compile(r"https://github\.com/([^/]+/[^/]+)/(?:issues|pull)/([0-9]+)")
STEERING = "human_steering"


def _where(url: str | None, place: str, record: dict) -> tuple[str, int]:
    match = _WHERE.match(str(url or ""))
    if match:
        return match.group(1), int(match.group(2))
    for name, repository, number in conversation.places(record):
        if name == place:
            return repository, number
    return collect.CONTROL_REPO, int(record["tracking_issue"]["number"])


def _trust(item: dict) -> tuple[str, str]:
    trust = item.get("trust")
    if trust not in collect.TRUST_LEVELS:
        # Recorded before trust levels were stored: the command authority's
        # when it steered, and otherwise an upstream maintainer's, the only
        # other account recorded then.
        trust = collect.AUTHORITY if item.get("authority") is True \
            or item.get("edit_unverified") else collect.UNTRUSTED_MAINTAINER
    role = item.get("role") or collect.author_role(trust, item.get("author_association"))
    return trust, role


def convert(item: dict, record: dict, crawled: dict) -> tuple[dict, bool]:
    """The ``conversation`` item of an item of the earlier format, and
    whether its body was widened from a cut one (the crawl returned the same
    version in full)."""
    place, kind = SOURCES[item["source"]]
    repository, number = _where(item.get("url"), place, record)
    trust, role = _trust(item)
    found = crawled.get((place, kind, str(item.get("id"))))
    same = found is not None and found.get("version") == item.get("version")
    author_type = ((found or {}).get("author") or {}).get("type") \
        or ("Bot" if trust == collect.UNTRUSTED_BOT else "User")
    out = {"place": place, "kind": kind, "repository": repository, "number": number,
           "id": item.get("id"), "version": str(item.get("version")),
           "author": {"login": item.get("author"), "id": item.get("author_id"),
                      "type": author_type, "association": item.get("author_association")},
           "trust": trust, "role": role, "authority": item.get("authority") is True,
           "url": item.get("url"), "body": item.get("body") or ""}
    for name in ("created_at", "updated_at"):
        if isinstance(item.get(name), str):
            out[name] = item[name]
    if isinstance(item.get("supersedes"), str):
        out["supersedes"] = item["supersedes"]
    if item.get("edit_unverified"):
        out["edit_unverified"] = True
    if kind == "review":
        out["state"] = item.get("review_state")
        out["commit_id"] = item.get("commit_id")
        if isinstance(item.get("created_at"), str):
            out["submitted_at"] = item["created_at"]
    elif kind == "review_comment":
        out["review_id"] = (found or {}).get("review_id")
        out["in_reply_to"] = item.get("in_reply_to")
        for name in ("path", "line", "commit_id"):
            if item.get(name) is not None:
                out[name] = item[name]
        for name in STRUCTURAL:
            if found is not None and found.get(name) is not None:
                out[name] = found[name]
    elif kind == "description":
        out["title"] = (found or {}).get("title") or ""
    widened = False
    if same:
        for name, value in found.items():
            if name in ("trust", "role", "authority", "edit_unverified", "supersedes"):
                continue
            out[name] = value
        widened = bool(_TRUNCATED.search(item.get("body") or "")) \
            and (found.get("body") or "") != (item.get("body") or "")
    return out, widened


def _bytes(record: dict) -> bytes:
    """The bytes the store writes for ``record`` (``state.StateStore``)."""
    return canonical_json(state.normalize_state_text(record)).encode("utf-8")


def _history_items(old: dict) -> set:
    """The (place, kind, id) of every item the earlier history delivered."""
    found = set()
    entries = list(old.get("steering") or []) + [
        t for t in old.get("timeline") or [] if t.get("kind") in COMMENT_ENTRIES]
    for item in entries:
        where = SOURCES.get(item.get("source"))
        if where is not None:
            found.add((where[0], where[1], str(item.get("id"))))
    return found


def _timeline(old: dict, items: list[dict], evidence: dict) -> list[dict]:
    out = []
    for entry in old.get("timeline") or []:
        if entry.get("kind") in COMMENT_ENTRIES:
            continue
        entry = dict(entry)
        if entry.get("kind") in ("review_feedback", "review_inquiry"):
            ev = evidence.get(entry.get("evidence_id")) or {}
            entry = {"kind": entry["kind"], "evidence_id": entry["evidence_id"],
                     "at": entry.get("at"), "items": task_history._feedback_refs(ev, items)}
        out.append(entry)
    for seq, entry in enumerate(out, 1):
        entry["seq"] = seq
    return out


def _plans(old: dict, record: dict, evidence: dict, at: str) -> list[dict]:
    if isinstance(old.get("plans"), list):
        return old["plans"]
    plans = sorted((e for e in evidence.values()
                    if e.get("kind") == "plan" and e.get("contribution_id") == record[
                        "contribution_id"] and str(e.get("collected_at") or "") <= at),
                   key=lambda e: (str(e.get("collected_at") or ""), str(e.get("evidence_id"))))
    out = [task_history._plan_entry(e, record) for e in plans]
    for index, entry in enumerate(out):
        entry["current"] = index == len(out) - 1
    return out


def _completeness(old: dict) -> dict:
    out = {}
    for source in old.get("steering_unreadable") or []:
        where = SOURCES.get(source)
        if where is not None:
            out[f"{where[0]}/{conversation.LIST_OF[where[1]]}"] = {"unreadable": True}
    return out


def _time(item: dict) -> str:
    return str(item.get("created_at") or item.get("submitted_at") or "")


def migrate(root: Path, policy: dict, *, now: str, run: dict | None = None,
            api=None) -> list[str]:
    """Rewrite the evidence of the checkout ``root`` and return the state
    paths written. ``api`` reads GitHub (``migrate.migration_api``); with
    ``None`` nothing is crawled."""
    root = Path(root)
    store = state.StateStore(root, policy, run=run)
    evidence = {r["evidence_id"]: r for _, r in state._read_kind(root, "evidence")
                if isinstance(r, dict) and r.get("evidence_id")}
    records = [r for _, r in state._read_kind(root, "contributions")
               if isinstance(r, dict) and r.get("contribution_id")]
    authority = policy["command_authority"]["actor_ids"]
    for record in sorted(records, key=lambda r: r["contribution_id"]):
        cid = record["contribution_id"]
        # Offline (``state validate`` of a checkout) nothing is crawled:
        # what the checkout holds is rewritten, in the same shapes.
        collected = conversation.read(api, record, authority, now=now) if api is not None \
            else {"items": [], "lists": {}, "places": [], "unreadable": [], "failed": {}}
        crawled = conversation.latest(collected["items"])
        # 1. Every steering record, rewritten in place as conversation.
        widened: set = set()
        steering = sorted((e for e in evidence.values()
                           if e.get("kind") == STEERING and e.get("contribution_id") == cid),
                          key=lambda e: (str(e.get("collected_at") or ""), e["evidence_id"]))
        for old in steering:
            items = []
            for item in (old.get("data") or {}).get("items") or []:
                if item.get("source") not in SOURCES:
                    continue
                new, cut = convert(item, record, crawled)
                schemas.validate("conversation_item", new)
                items.append(new)
                if cut:
                    widened.add(conversation.key(new))
            counts: dict[str, int] = {}
            for item in items:
                counts[f"{item['place']} {item['kind']}"] = \
                    counts.get(f"{item['place']} {item['kind']}", 0) + 1
            rewritten = {
                "schema_version": 1, "evidence_id": old["evidence_id"],
                "contribution_id": cid, "kind": conversation.KIND,
                "policy_version": old.get("policy_version", "unknown"),
                "collected_at": old["collected_at"],
                "summary": ("Conversation items (rewritten from the earlier steering format): "
                            + ("; ".join(f"{k}: {v}" for k, v in sorted(counts.items()))
                               or "none"))[:8000],
                "limitations": [conversation.NOTICE],
                "data": {"schema_version": conversation.SCHEMA_VERSION, "items": items,
                         "lists": {}},
                "digests": dict(old.get("digests") or {}),
            }
            evidence[old["evidence_id"]] = rewritten
            store.stage("evidence", rewritten)
        # 2. What the crawl found that was never recorded, and deletions.
        new = conversation.new_evidence(record, collected, evidence, policy=policy, now=now)
        crawl_keys = set()
        if new is not None:
            evidence[new["evidence_id"]] = new
            store.stage("evidence", new)
            crawl_keys = {conversation.key(i) for i in new["data"]["items"]}
        ledger = conversation.recorded(cid, evidence)
        # 3. Every history of the contribution, oldest first.
        histories = sorted((e for e in evidence.values()
                            if e.get("kind") == task_history.KIND
                            and e.get("contribution_id") == cid),
                           key=lambda e: (str(e.get("collected_at") or ""), e["evidence_id"]))
        previous: set | None = None
        for old_record in histories:
            old = old_record.get("data") or {}
            if old.get("schema_version") == task_history.SCHEMA_VERSION:
                previous = {conversation.key(i) for i in old.get("conversation") or []}
                continue
            at = str(old_record.get("collected_at") or "")
            work = dict(old.get("work") or {})
            task = (evidence.get(task_build.evidence_id(work.get("dedupe_key") or "")) or {})
            data = task.get("data") or {}
            delivered = _history_items(old)
            candidates, undelivered = [], set()
            for item in ledger:
                k = conversation.key(item)
                if item.get("deleted"):
                    continue
                if k in crawl_keys:
                    if _time(item) > at or not _time(item):
                        continue
                    undelivered.add(k)
                else:
                    holder = evidence.get(item.get("evidence_id")) or {}
                    if str(holder.get("collected_at") or "") > at:
                        continue
                    if (item["place"], item["kind"], str(item["id"])) not in delivered \
                            or k in widened:
                        undelivered.add(k)
                candidates.append(item)
            entries = task_history.conversation_entries(candidates, previous)
            for entry in entries:
                if conversation.key(entry) in undelivered:
                    entry["delivered"] = False
            previous = {conversation.key(i) for i in entries}
            requested = ((data.get("context") or {}).get("requested_at")) or at
            out_work = {"dedupe_key": work.get("dedupe_key"), "task": work.get("task"),
                        "generation": int(work.get("generation", 0)),
                        "revision": work.get("revision"), "requested_at": requested}
            for name in ("expected_head", "base_sha"):
                if isinstance(data.get(name), str):
                    out_work[name] = data[name]
            feedback = []
            for fid in data.get("feedback_evidence_ids") or []:
                ev = evidence.get(fid)
                if isinstance(ev, dict) and ev.get("kind") in ("human_relay", "human_inquiry"):
                    feedback.append({"evidence_id": fid,
                                     "trigger": "repair" if ev["kind"] == "human_relay"
                                     else "inquiry",
                                     "items": task_history._feedback_refs(ev, ledger)})
            sources = set(old.get("sources") or [])
            sources |= {e.get("evidence_id") for e in entries if e.get("evidence_id")}
            doc = {"schema_version": task_history.SCHEMA_VERSION, "work": out_work,
                   "notice": task_history.NOTICE,
                   "places": task_history._places(record, collected, ledger),
                   "conversation": entries, "completeness": _completeness(old),
                   "feedback": feedback, "plans": _plans(old, record, evidence, at),
                   "timeline": _timeline(old, ledger, evidence), "sources": sorted(sources)}
            schemas.validate("work_history", doc)
            rewritten = dict(old_record, data=doc, summary=task_history.summary(doc),
                             limitations=[task_history.NOTICE,
                                          f"Rewritten on {now} from an earlier format of the "
                                          "history: an item with delivered false was not in "
                                          "the history its task received."])
            evidence[old_record["evidence_id"]] = rewritten
            store.stage("evidence", rewritten)
            # 4. The task file that names this history, with its new digest.
            reference = (data.get("context") or {}).get("history") or {}
            if task and reference.get("evidence_id") == old_record["evidence_id"]:
                digest = hashlib.sha256(_bytes(rewritten)).hexdigest()
                if reference.get("sha256") != digest:
                    context = dict(data["context"], history=dict(reference, sha256=digest))
                    updated = json.loads(json.dumps(task))
                    updated["data"] = dict(data, context=context)
                    evidence[task["evidence_id"]] = updated
                    store.stage("evidence", updated)
    return store.write_staged()
