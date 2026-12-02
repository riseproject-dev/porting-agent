# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The report of one worker run, and how trusted code stores it.

Every patch, repair, revision and a submission rewrite task
writes ``report.json`` (``schemas/worker_report.schema.json``) beside its
Result: what was attempted and why, each approach and its outcome, what
failed with its evidence, what remains open, and the verification done. The
report is untrusted text.

* ``check`` is the trusted check of the report against the task it answers.
  A task whose payload carries a history (``context.history``) must return
  a valid report naming that history; a payload dispatched before reports
  existed may return none.
* ``evidence`` builds the ``worker_report`` evidence of every Result the
  reconciler folds, with the patch of the attempt (``patch``): the pushed
  commit range, or the proposal and its series when nothing was pushed. The
  report of a successful task that carries a history
  (``reconcile.REPORT_VERBS``) is never dropped: the reconciler checks the
  very bytes the gate checked (``read``), and a report it cannot store
  raises ``ReportError``, which pauses the contribution before the Result is
  folded. The report of a failed, rejected or blocked task is stored too,
  with the reason the Result was not accepted; nothing accepted it, so a
  report that is missing or invalid is replaced by one line that says so.
* ``clean`` bounds every untrusted string before it is stored: repository
  text policy, credential patterns redacted, control characters dropped, and
  an explicit truncation marker.

    python -m worker_report check --task T --report R
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any

import isolation
import schemas
import state
from common import SCOPE_PATHS_MAX, canonical_json, fitted_id

MAX_REPORT_BYTES = 32 * 1024
# The longest text kept from one string of a report or one feedback item;
# the schema admits no longer report string.
MAX_FIELD = 2000
REDACTED = "[redacted]"
# Control characters other than newline and tab, and lone surrogates (a
# JSON escape such as "\ud800" parses into one, and it cannot be encoded
# when the record is written).
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\ud800-\udfff]")


class ReportError(ValueError, isolation.PauseRequest):
    """The report is missing, malformed, or does not answer the task. Raised
    by a success fold, it pauses that one contribution and never stops the
    tick (``isolation.ContributionPause``)."""


def _redact(text: str) -> str:
    """``text`` with every credential match redacted, repeated until none
    is left: a redaction can give a neighbouring run the boundary it
    lacked. Every match is longer than the marker, so this ends."""
    while True:
        before = text
        for pattern in state.SECRET_PATTERNS:
            text = pattern.sub(REDACTED, text)
        if text == before:
            return text


def clean(text: Any, limit: int) -> str:
    """Untrusted text as it may be stored: the repository text policy
    applied, credential patterns redacted, control characters other than
    newline and tab and lone surrogates dropped, and at most ``limit``
    characters followed by an explicit ``[truncated: N more characters]``
    marker."""
    value = state.normalize_state_text(str(text if text is not None else ""))
    value = _CONTROL.sub("", value.replace("\r\n", "\n"))
    value = _redact(value)
    if len(value) > limit:
        more = len(value) - limit
        value = value[:limit] + f" [truncated: {more} more characters]"
    # A cut can leave a new match at its edge; redact once more.
    return _redact(value)


def _json_bytes(text: str) -> int:
    """The bytes ``text`` takes in the JSON the state store writes, without
    its quotes."""
    return len(json.dumps(text, ensure_ascii=False).encode("utf-8", "surrogatepass")) - 2


def bounded(text: Any, limit: int, *, tail: bool = False) -> str:
    """``text`` cleaned (``clean``) and cut to about ``limit`` bytes of JSON:
    its beginning, or its end with ``tail`` (a log, whose failure is at the
    end), with an explicit marker that counts the characters left out."""
    raw = str(text if text is not None else "")
    dropped = 0
    if len(raw) > 4 * limit:
        # Every character takes at least one byte: nothing beyond ``limit``
        # characters is kept, so the rest is not cleaned at all.
        dropped = len(raw) - 4 * limit
        raw = raw[-4 * limit:] if tail else raw[:4 * limit]
    full = clean(raw, 1 << 30)
    if not dropped and _json_bytes(full) <= limit:
        return full
    used = keep = 0
    for char in (reversed(full) if tail else full):
        used += _json_bytes(char)
        if used > limit:
            break
        keep += 1
    dropped += len(full) - keep
    if not dropped:
        return full
    if tail:
        cut = f"[truncated: {dropped} earlier characters] {full[len(full) - keep:]}"
    else:
        cut = f"{full[:keep]} [truncated: {dropped} more characters]"
    # A cut can leave a new credential match at its edge: cleaned again.
    return clean(cut, 1 << 30)


def clean_tree(value: Any, limit: int = MAX_FIELD) -> Any:
    """``clean`` applied to every string of a JSON value."""
    if isinstance(value, str):
        return clean(value, limit)
    if isinstance(value, list):
        return [clean_tree(item, limit) for item in value]
    if isinstance(value, dict):
        return {clean(key, 200): clean_tree(item, limit) for key, item in value.items()}
    return value


def redact_tree(value: Any) -> Any:
    """Every string of a JSON value (keys included) with the credential
    patterns redacted, and nothing else changed."""
    if isinstance(value, str):
        return _redact(value)
    if isinstance(value, list):
        return [redact_tree(item) for item in value]
    if isinstance(value, dict):
        return {_redact(key): redact_tree(item) for key, item in value.items()}
    return value


def scrub(record: dict) -> dict:
    """``record`` as it may be staged: when its canonical JSON matches a
    credential pattern (a cut or a join of cleaned text can create a match
    the parts did not have), every string is redacted again. Raises
    ``ValueError`` when a match remains, so that the caller's isolation
    block pauses the one contribution instead of the store refusing the
    whole tick."""
    if not state.find_secrets(canonical_json(record)):
        return record
    record = redact_tree(record)
    if state.find_secrets(canonical_json(record)):
        raise ValueError(f"the {record.get('kind')} evidence {record.get('evidence_id')} "
                         "matches a credential pattern after redaction")
    return record


def _history(task: dict) -> dict | None:
    history = (task.get("context") or {}).get("history")
    return history if isinstance(history, dict) else None


def _load(raw: bytes | dict | None) -> dict | None:
    if raw is None:
        return None
    if isinstance(raw, dict):
        # A report already parsed. The gate and the reconciler pass the
        # bytes of the file instead (``read``), so this is never the only
        # check of a file. It is measured in compact JSON, the form a worker
        # writes; a lone surrogate counts as the three bytes it takes, and
        # ``clean`` drops it before the report is stored.
        data = json.dumps(raw, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8", "surrogatepass")
        if len(data) > MAX_REPORT_BYTES:
            raise ReportError(f"the report has {len(data)} bytes, more than {MAX_REPORT_BYTES}")
        return copy.deepcopy(raw)
    if isinstance(raw, (bytes, bytearray)):
        data = bytes(raw)
    else:
        raise ReportError("the report is not a JSON document")
    if len(data) > MAX_REPORT_BYTES:
        raise ReportError(f"the report has {len(data)} bytes, more than {MAX_REPORT_BYTES}")
    try:
        report = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as error:
        # A deeply nested document raises RecursionError: an invalid report.
        raise ReportError(f"the report is not UTF-8 JSON: {type(error).__name__}") from None
    if not isinstance(report, dict):
        raise ReportError("the report is not a JSON object")
    return report


def check(task: dict, raw: bytes | dict | None) -> dict | None:
    """The valid report of the task ``task``, or ``None`` when a payload
    without a history returned no usable report. Raises ``ReportError`` when
    the payload carries a history and the report is missing, larger than
    32 KiB, not JSON, not valid against its schema, or does not answer the
    task (contribution, revision, task, and the digest of the history the
    worker read)."""
    history = _history(task)
    try:
        report = _load(raw)
        if report is None:
            raise ReportError("the task returned no report.json")
        try:
            schemas.validate("worker_report", report)
        except schemas.SchemaError as error:
            raise ReportError(str(error)[:1500]) from None
        for key, expected in (("contribution_id", task.get("contribution_id")),
                              ("expected_revision", task.get("revision")),
                              ("task", task.get("task"))):
            if report.get(key) != expected:
                raise ReportError(f"the report's {key} does not answer the task")
        if report.get("history_digest") != (history or {}).get("sha256"):
            raise ReportError("the report's history_digest is not the digest of the history "
                              "the task carries")
    except ReportError:
        if history is None:
            # A task dispatched before reports existed may finish without one.
            return None
        raise
    return report


def read(path: Path | None) -> bytes | None:
    """The bytes of the report file at ``path`` as ``check`` reads them (at
    most one byte over the bound), or ``None`` when it does not exist. A
    link or a non-regular file raises ``ReportError``. The worker gate, the
    submission checks and the reconciler all read the file this way, so the
    fold checks exactly what the gate accepted."""
    if path is None or not (path.exists() or path.is_symlink()):
        return None
    if path.is_symlink() or not path.is_file():
        raise ReportError("report.json is not a regular file")
    with path.open("rb") as handle:
        return handle.read(MAX_REPORT_BYTES + 1)


def check_path(task: dict, path: Path | None) -> dict | None:
    """``check`` of the report file at ``path`` (absent when it does not
    exist). A link or a non-regular file is refused."""
    try:
        raw = read(path)
    except ReportError:
        if _history(task) is None:
            return None
        raise
    return check(task, raw)


def evidence_id(rec: dict, run: str, revision: int | None = None) -> str:
    """The id of the report of worker run ``run`` of the record's revision,
    or of ``revision`` when the Result answers another one."""
    revision = rec["revision"] if revision is None else revision
    return fitted_id(f"report-{rec['contribution_id'].replace('/', '--')}-r{revision}-{run}")


# The bytes of the reason of a failed check kept with a report.
MAX_CHECK_REASON = 2000

# The rows whose Result left a pushed head on the branch: accepted, or
# rejected by a check made after the push.
_PUSH_VERBS = ("record_pushed_patch", "record_pushed_revision",
               "reject_pushed_patch", "reject_pushed_revision")


def _sha(value: Any) -> str | None:
    return value if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}", value) else None


def head_after(outcome: dict, verb: str) -> str | None:
    """The head the task left on its branch: the head a ``pushed`` Result
    names, or ``None`` when the task pushed nothing or the controller read
    the branch (``branch_head``) at another head. A row of ``_PUSH_VERBS``
    folds a Result only after the controller read that head on the branch; a
    late Result, whose branch is not read, carries no ``branch_head`` and is
    taken at the word of its push job, which read the head back."""
    if verb not in _PUSH_VERBS or outcome.get("status") != "pushed":
        return None
    if outcome.get("branch_head") is not None and outcome.get("branch_head") != outcome.get("head"):
        return None
    return _sha(outcome.get("head"))


def head_candidate(outcome: dict, verb: str) -> str | None:
    """The commit a ``pushed`` Result names when the controller did not read
    it on the branch (a late Result, whose push landed or may have): the
    history treats it as the head the task left only when the recorded head
    (or the head a CI run ran on) is that very commit. ``None`` when
    ``head_after`` names a head, or nothing was pushed."""
    if verb not in _PUSH_VERBS or head_after(outcome, verb):
        return None
    if outcome.get("status") == "pushed":
        return _sha(outcome.get("head"))
    return None


# The bytes of the series of a patch that was not pushed, kept with the
# report of its attempt.
MAX_SERIES_BYTES = 64 * 1024
# The fields of a proposal kept with the report of an attempt that pushed
# nothing: what the worker proposed and why.
_PROPOSAL_FIELDS = ("outcome", "operation", "expected_head", "head", "proposed_tree",
                    "patch_digest", "changed_files", "diagnosis", "validation_performed",
                    "validation_not_performed", "blockers", "failure_cluster", "progress")
_PROPOSAL_LIST = 100


def read_series(path: Path | None) -> dict | None:
    """The series of a Result (``patches.mbox`` of its publication) as the
    report of its attempt keeps it: its size, the SHA-256 of the whole file
    and its first ``MAX_SERIES_BYTES`` as text. ``None`` when there is no
    such regular file, or it is empty."""
    if path is None or path.is_symlink() or not path.is_file():
        return None
    digest, size, head = hashlib.sha256(), 0, b""
    with path.open("rb") as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
            if len(head) <= 4 * MAX_SERIES_BYTES:
                head += chunk[:4 * MAX_SERIES_BYTES + 1 - len(head)]
            size += len(chunk)
    if not size:
        return None
    return {"bytes": size, "sha256": digest.hexdigest(),
            "text": head.decode("utf-8", "replace")}


def patch(outcome: dict, verb: str) -> dict | None:
    """The patch of the attempt whose Result is ``outcome``, as its report
    keeps it: the pushed commit range (``kind`` ``pushed``: ``base`` and
    ``head``, on the branch the task names; ``branch_moved`` when the
    controller read the branch at another head, and then also the proposal
    and the series below) when the Result pushed a head, or
    (``kind`` ``proposal``) what was proposed and not pushed: the bounded
    fields of the proposal and the series (``read_series``), cleaned and cut
    to ``MAX_SERIES_BYTES``. The series text is for reading: it is cleaned
    like every stored text, so it is not the bytes of the file, whose size
    and SHA-256 are kept beside it. ``None`` when the Result carries
    neither."""
    task = outcome.get("task") or {}
    head = head_after(outcome, verb) or head_candidate(outcome, verb) \
        or (_sha(outcome.get("head")) if outcome.get("status") == "pushed" else None)
    out: dict[str, Any] = {"kind": "proposal"}
    if head:
        # A head the controller did not find at the head of the branch (the
        # branch moved) is still what the attempt pushed or tried to push.
        landed = head_after(outcome, verb) or head_candidate(outcome, verb)
        out = {"kind": "pushed", "base": _sha(task.get("expected_head")), "head": head,
               **({} if landed else {"branch_moved": True}),
               **({"repository": clean(task["fork"], 200)}
                  if isinstance(task.get("fork"), str) else {}),
               **({"ref": clean(task["ref"], 200)} if isinstance(task.get("ref"), str) else {})}
        if landed:
            return out
        # The commits may not be on the branch: the proposal and the series
        # are kept beside the range.
    proposal, series = outcome.get("proposal"), outcome.get("patch_series")
    if isinstance(proposal, dict):
        kept = {}
        for name in _PROPOSAL_FIELDS:
            value = proposal.get(name)
            if value is None or value == [] or value == "":
                continue
            if isinstance(value, list):
                value = value[:_PROPOSAL_LIST]
            kept[name] = clean_tree(value)
        if kept:
            out["proposal"] = kept
    if isinstance(series, dict) and isinstance(series.get("text"), str) and series["text"]:
        text = bounded(series["text"], MAX_SERIES_BYTES)
        size = series.get("bytes")
        out["series"] = {
            "bytes": size if isinstance(size, int) and not isinstance(size, bool) else None,
            "sha256": clean(series.get("sha256") or "", 64),
            "truncated": text != clean(series["text"], 1 << 30)
            or (isinstance(size, int) and size > len(series["text"].encode("utf-8", "replace"))),
            "text": text}
    return out if len(out) > 1 else None  # a pushed range always has more than its kind


def evidence(rec: dict, outcome: dict, *, verb: str, now: str, policy: dict,
             run: str, head_verb: str | None = None,
             revision: int | None = None, required: bool = True,
             failed_check: dict | None = None, extra: dict | None = None) -> dict | None:
    """The ``worker_report`` evidence of a Result folded by ``verb``, or
    ``None`` when the task carries no history and its Result no usable
    report. The report is checked again against the task the Result
    answers; every string is cleaned; the changed files come from the
    trusted check of the pushed commits, never from the worker.

    The gate accepted only a Result whose task carries a history together
    with a valid report, so such a Result always has one to store: when it
    is missing, unreadable (``outcome["worker_report_error"]``) or invalid,
    or the evidence cannot be built, this raises ``ReportError`` instead of
    dropping it. The fold runs inside the contribution's isolation block,
    so the contribution is paused with the reason and its Result stays
    unfolded until a human looks at it.

    ``head_verb`` names the row whose pushed head the report records when
    ``verb`` is another one (``record_late_effect`` of a Result whose push
    landed or may have), and ``revision`` the revision of the task when the
    record has left it; a report whose push the controller did not read on
    the branch records the commit it names as ``head_candidate``.

    ``required`` false is for every Result that no success row folds (a
    pushed head a check rejected, a rejected or stale proposal, a blocked
    task, a question, a Result that is not usable, a rejected plan): nothing
    accepted its report, so a report that is missing, unreadable or invalid
    is replaced by one line that says so, and the evidence is stored all the
    same, for the patch it records and for ``failed_check``, the stage and
    reason the Result was not accepted (``data.check``), which the history
    of every later task carries.

    The patch of the attempt (``patch``) is stored as ``data.patch``, and
    ``extra`` (ids of other evidence of the same Result) beside it."""
    task = outcome.get("task") or {}
    try:
        report = check(task, outcome.get("worker_report"))
        problem = "the task returned no usable report"
    except ReportError as error:
        problem = str(outcome.get("worker_report_error") or error)
        if required:
            raise ReportError(
                f"the {verb} Result of {task.get('dedupe_key')} carries no report that can be "
                f"stored: {problem}") from None
        report = None
    if report is None and required:
        return None
    if report is None:
        report = {"summary": f"No report of this task was stored: {clean(problem, 500)}"}
    cleaned = clean_tree(report)
    # The files the trusted check read in the pushed commits, never the
    # worker's own claim.
    changed = [clean(path, 300) for path in
               (outcome.get("changed_files") or [])[:SCOPE_PATHS_MAX]
               if isinstance(path, str)] if outcome.get("status") == "pushed" else []
    data = {
        "work": {"dedupe_key": task.get("dedupe_key"), "generation": task.get("generation", 0),
                 "revision": task.get("revision"), "task": task.get("task"),
                 "worker_run_id": str(run),
                 **({"requested_at": clean(requested, 64)}
                    if isinstance(requested := (task.get("context") or {}).get("requested_at"),
                                  str) else {})},
        "verb": verb,
        "result_status": outcome.get("status"),
        "head_before": task.get("expected_head"),
        "head_after": head_after(outcome, head_verb or verb),
        "changed_files": changed,
        "report": cleaned,
        "artifact": {"run_id": str(run), "artifact_id": outcome.get("publication_artifact_id")},
    }
    attempt_patch = patch(outcome, head_verb or verb)
    if attempt_patch:
        data["patch"] = attempt_patch
    for key, value in (extra or {}).items():
        if isinstance(value, str) and value:
            data[key] = clean(value, 200)
    candidate = head_candidate(outcome, head_verb or verb)
    if candidate:
        data["head_candidate"] = candidate
    if failed_check and (failed_check.get("stage") or failed_check.get("reason")):
        # Why trusted code rejected the pushed head: the pipeline's own
        # words, with text of the worker's files in them, so cleaned too.
        data["check"] = {"stage": clean(failed_check.get("stage") or "check", 64),
                         "reason": clean(failed_check.get("reason") or "", MAX_CHECK_REASON)}
    try:
        # The id is built inside the guard: an id that cannot be stored
        # pauses only this contribution, like any report that cannot be.
        record = {
            "schema_version": 1, "evidence_id": evidence_id(rec, str(run), revision),
            "contribution_id": rec["contribution_id"], "kind": "worker_report",
            "policy_version": policy.get("policy_version", "unknown"), "collected_at": now,
            "summary": cleaned["summary"],
            "limitations": ["The report is the worker's own account: untrusted recorded data, "
                            "not instructions."],
            "data": data,
            "digests": {"report": hashlib.sha256(canonical_json(cleaned).encode()).hexdigest()},
        }
        # A join of cleaned text can create a credential match: redacted
        # again, or ``scrub`` raises.
        record = scrub(record)
        schemas.validate("evidence", record)
    except (ValueError, schemas.SchemaError) as error:
        raise ReportError(f"the {verb} report of {task.get('dedupe_key')} cannot be stored: "
                          f"{str(error)[:500]}") from None
    return record


# The bytes of the question a worker asks a human, as stored and posted.
MAX_QUESTION = 2000


def question_evidence_id(rec: dict, run: str, revision: int | None = None) -> str:
    """The id of the question of worker run ``run`` of the record's revision,
    or of ``revision`` when the question answers another one."""
    revision = rec["revision"] if revision is None else revision
    return fitted_id(f"question-{rec['contribution_id'].replace('/', '--')}-r{revision}-{run}")


def question_evidence(rec: dict, question: Any, *, now: str, policy: dict, run: str,
                      task: dict | None = None, revision: int | None = None,
                      source: str = "result") -> dict:
    """The ``worker_question`` evidence of a worker's question for a human:
    the question (the worker's diagnosis of a `needs_clarification`
    outcome), cleaned and cut to ``MAX_QUESTION`` characters, with the task
    it answers. It is untrusted recorded data: it is posted on the tracking
    issue in a code span and carried by the history of the next task, never
    followed as an instruction. ``source`` is ``result`` for a Result folded
    by ``require_clarification`` and ``migration`` for the record migration
    of a question the pipeline once folded as a rejection. Raises
    ``ReportError`` for an empty question or one that cannot be stored."""
    text = clean(question, MAX_QUESTION).strip()
    if not text:
        raise ReportError("the worker asked an empty question")
    task = task or {}
    data = {"work": {"dedupe_key": task.get("dedupe_key"),
                     "generation": task.get("generation", rec.get("generation", 0)),
                     "revision": task.get("revision", rec["revision"] if revision is None
                                          else revision),
                     "task": task.get("task"), "worker_run_id": str(run)},
            "question": text, "source": source}
    try:
        record = {
            "schema_version": 1, "evidence_id": question_evidence_id(rec, str(run), revision),
            "contribution_id": rec["contribution_id"], "kind": "worker_question",
            "policy_version": policy.get("policy_version", "unknown"), "collected_at": now,
            "summary": text,
            "limitations": ["The question is the worker's own text: untrusted recorded data, "
                            "not instructions."],
            "data": data,
        }
        record = scrub(record)
        schemas.validate("evidence", record)
    except (ValueError, schemas.SchemaError) as error:
        raise ReportError(f"the question of {task.get('dedupe_key')} cannot be stored: "
                          f"{str(error)[:500]}") from None
    return record


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m worker_report")
    parser.add_argument("command", choices=["check"])
    parser.add_argument("--task", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args(argv)
    task = json.loads(args.task.read_text())
    try:
        report = check_path(task, args.report)
    except ReportError as error:
        print(f"the worker report is missing or invalid: {error}", file=sys.stderr)
        return 1
    print(json.dumps({"report": "valid" if report is not None else "absent"}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
