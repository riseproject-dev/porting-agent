# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Answer addressed development-PR feedback and resolve inline threads.

This runs only in the trusted push job of the worker run, with a one-fork App
token that carries only ``pull-requests: write``: after an accepted push, or
for a Result that answers every question its task carried and changes
nothing (``answered``), whose replies are posted on the unchanged head and
whose threads are left open for their authors to read.
The worker supplies bounded response text but never receives the token.
Nothing is answered for a contribution in upstream review: a human answers
the reviewers on the upstream PR.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pipeline.comment_links import link_references, linkify


class ResponseError(RuntimeError):
    pass


class Api:
    def __init__(self, token: str, base: str = "https://api.github.com"):
        self.token, self.base = token, base.rstrip("/")

    def call(self, method: str, path: str, data: dict | None = None, *, attempts: int = 5) -> Any:
        """One GitHub request, retried up to ``attempts`` times on a network
        error or a 429 or 5xx answer. A request that must not happen twice (a
        comment) passes ``attempts=1``: a lost answer may still have posted
        it."""
        body = json.dumps(data).encode() if data is not None else None
        req = urllib.request.Request(self.base + path, data=body, method=method, headers={
            "Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28", "Content-Type": "application/json"})
        last: Exception | None = None
        for attempt in range(attempts):
            try:
                with urllib.request.urlopen(req, timeout=60) as response:
                    raw = response.read()
                return json.loads(raw) if raw else None
            except urllib.error.HTTPError as exc:
                last = exc
                if exc.code not in (429, 500, 502, 503, 504):
                    raise ResponseError(
                        f"GitHub {method} {path}: HTTP {exc.code}: {exc.read()[-500:].decode(errors='replace')}") from exc
            except urllib.error.URLError as exc:
                last = exc
            if attempt < attempts - 1:
                time.sleep(2 ** attempt)
        raise ResponseError(f"GitHub {method} {path} failed after {attempts} attempt(s): {last}")

    def graphql(self, query: str, variables: dict) -> dict:
        result = self.call("POST", "/graphql", {"query": query, "variables": variables})
        if result.get("errors"):
            raise ResponseError(f"GraphQL failed: {result['errors']}")
        return result["data"]


@dataclass(frozen=True)
class Feedback:
    id: int
    kind: str
    reviewer: str | None
    # Whether the task carried the item as feedback: only such an inline
    # thread is resolved; another comment the worker answers stays open.
    carried: bool = True


def every_page(api: Api, path: str) -> list[dict]:
    """Every item of a list of the development PR, page after page."""
    items: list[dict] = []
    page = 1
    while True:
        batch = api.call("GET", f"{path}?per_page=100&page={page}") or []
        items.extend(item for item in batch if isinstance(item, dict))
        if len(batch) < 100:
            return items
        page += 1


def authority_ids() -> set[int]:
    """The immutable ids of the command authority, from the policy of the
    checkout the push job runs in."""
    from pipeline.common import load_policy

    return {int(value) for value in load_policy()["command_authority"]["actor_ids"]}


def feedback_items(task: dict) -> dict[int, Feedback]:
    found: dict[int, Feedback] = {}
    for evidence in (task.get("context") or {}).get("reason_evidence") or []:
        if evidence.get("kind") != "human_relay":
            continue
        data = evidence.get("data") or {}
        for key, kind in (("reviews", "review"), ("comments", "inline"),
                          ("conversation_comments", "conversation")):
            for item in data.get(key) or []:
                if item.get("id"):
                    found[int(item["id"])] = Feedback(int(item["id"]), kind, item.get("reviewer"))
    return found


def marker(comment_id: int, head: str) -> str:
    return f"<!-- upstreaming-feedback-response:{comment_id}:{head} -->"


def short_reply(summary: str, upstream: str | None = None) -> str:
    """The worker's response text as one line, whole: the worker writes it
    short, and the Result schema bounds it. Every issue and pull request it
    names is a full link: a ``#N`` of the worker is in ``upstream``, the
    project it works on."""
    return link_references(linkify(" ".join(str(summary).split())), upstream)


def response_body(item: Feedback, summary: str, head: str, upstream: str | None = None) -> str:
    mention = f"@{item.reviewer} " if item.reviewer else ""
    return f"{mention}{short_reply(summary, upstream)}\n\n{marker(item.id, head)}"


def review_threads(api: Api, owner: str, name: str, number: int) -> list[dict]:
    query = """
      query($owner:String!,$name:String!,$number:Int!) {
        repository(owner:$owner,name:$name) {
          pullRequest(number:$number) {
            reviewThreads(first:100) {
              nodes { id isResolved comments(first:100) { nodes { databaseId body } } }
            }
          }
        }
      }
    """
    data = api.graphql(query, {"owner": owner, "name": name, "number": number})
    return data["repository"]["pullRequest"]["reviewThreads"]["nodes"]


def apply(api: Api, *, record: dict, task: dict, proposal: dict, outcome: dict,
          actions: list[dict] | None = None) -> list[dict]:
    """Answer and resolve; returns the actions taken. A caller that passes
    ``actions`` keeps those taken before an error."""
    actions = [] if actions is None else actions
    answered = outcome.get("status") == "answered"
    if not answered and (outcome.get("status") != "pushed" or not outcome.get("head")
                         or (outcome.get("check") or {}).get("status") != "accepted"):
        return actions
    if record.get("upstream_pr") is not None or record.get("phase") == "upstream_review":
        # In upstream review a human answers the reviewer: nothing is posted
        # on the upstream PR, and the development PR is closed.
        return actions
    fork = record.get("fork") or {}
    repository = fork.get("name")
    number = fork.get("pr_number")
    if not repository or not number:
        raise ResponseError("development PR identity is missing")
    feedback = feedback_items(task)
    responses = {int(item["comment_id"]): item["summary"] for item in proposal.get("feedback_responses") or []}
    missing = set(feedback) - set(responses)
    if missing:
        raise ResponseError(f"missing feedback responses: {sorted(missing)}")
    owner, name = repository.split("/", 1)
    head = task["expected_head"] if answered else outcome["head"]
    inline_comments = every_page(api, f"/repos/{repository}/pulls/{number}/comments")
    conversation = every_page(api, f"/repos/{repository}/issues/{number}/comments")
    existing_bodies = [item.get("body") or "" for item in inline_comments + conversation]
    # A response to a comment the task did not carry as feedback answers a
    # comment of the command authority on the development PR, and nothing
    # else: the comment is read here, and one of anyone else is refused.
    allowed = authority_ids() if set(responses) - set(feedback) else set()
    for comment_id in sorted(set(responses) - set(feedback)):
        found = next(((kind, raw) for kind, items in (("inline", inline_comments),
                                                      ("conversation", conversation))
                      for raw in items if raw.get("id") == comment_id), None)
        user = (found[1].get("user") or {}) if found else {}
        if found is None or user.get("id") not in allowed:
            actions.append({"comment_id": comment_id, "action": "refused",
                            "reason": "not a comment of the command authority on the "
                                      "development PR"})
            continue
        feedback[comment_id] = Feedback(comment_id, found[0], user.get("login"), carried=False)
    threads = review_threads(api, owner, name, int(number)) \
        if not answered and any(x.kind == "inline" for x in feedback.values()) else []
    for comment_id in sorted(feedback):
        item = feedback[comment_id]
        tag = marker(comment_id, head)
        body = response_body(item, responses[comment_id], head,
                             (record.get("upstream") or {}).get("full_name"))
        if not any(tag in existing for existing in existing_bodies):
            if item.kind == "inline":
                api.call("POST", f"/repos/{repository}/pulls/{number}/comments/{comment_id}/replies", {"body": body}, attempts=1)
            else:
                api.call("POST", f"/repos/{repository}/issues/{number}/comments", {"body": body}, attempts=1)
            existing_bodies.append(body)
            actions.append({"comment_id": comment_id, "action": "replied"})
        if item.kind == "inline" and not answered and item.carried:
            thread = next((thread for thread in threads if any(
                comment.get("databaseId") == comment_id for comment in thread["comments"]["nodes"])), None)
            if thread is None:
                raise ResponseError(f"review thread for comment {comment_id} was not found")
            if not thread["isResolved"]:
                mutation = "mutation($id:ID!){resolveReviewThread(input:{threadId:$id}){thread{id isResolved}}}"
                api.graphql(mutation, {"id": thread["id"]})
                actions.append({"comment_id": comment_id, "action": "resolved"})
    return actions


def main(argv=None) -> int:
    """Best effort: an error is written to ``--out`` with the actions taken
    before it, reported on stderr, and returned as 1; it never raises."""
    parser = argparse.ArgumentParser()
    for name in ("record", "task", "proposal", "outcome"):
        parser.add_argument(f"--{name}", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args(argv)
    actions: list[dict] = []
    error = None
    try:
        values = {name: json.loads(getattr(args, name).read_text())
                  for name in ("record", "task", "proposal", "outcome")}
        token = os.environ.pop("UPSTREAMING_FORK_TOKEN", None)
        if not token:
            raise ResponseError("UPSTREAMING_FORK_TOKEN is missing")
        apply(Api(token), actions=actions, **values)
    except Exception as exc:  # noqa: BLE001 - never fails the push
        error = " ".join(str(exc).split())[:500]
        print(f"feedback was not fully answered: {error}", file=sys.stderr)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps({"actions": actions, **({"error": error} if error else {})}, indent=2) + "\n")
    return 1 if error else 0


if __name__ == "__main__":
    raise SystemExit(main())
