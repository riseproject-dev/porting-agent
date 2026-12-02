# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The operation table (``lifecycle.OPERATIONS``) and its engine in
``recovery``: every row, the single write path of an operation's status, the
lifecycle rows an operation fires, the launch budget, the fence of an open
operation, and ``resolve-operation``."""

import ast
import copy
import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

import capacity
import collect
import commands
import controller
import engine
import lifecycle as lc
import reconcile
import recovery
import schemas
from tests.helpers import (
    NOW,
    OWNER,
    SHA_A,
    SHA_C,
    STRANGER,
    apply_command,
    contribution,
    holding_task,
    policy,
    refusal,
)

ROOT = Path(__file__).resolve().parents[1]
POLICY = policy(read_only=False)
T = datetime.fromisoformat(NOW)
RECEIPT = {"command_id": "comment-9", "comment_id": 9, "issue_number": 12,
           "content_digest": "d" * 64, "actor": OWNER}


def resolution_record(op, disposition="not-launched", receipt=RECEIPT):
    """The schema-valid resolution evidence the controller writes for ``op``."""
    record = controller.resolution_evidence(op, resolve_command(op, disposition), receipt,
                                            contribution(), POLICY, NOW)
    schemas.validate("evidence", record)
    return record


def operation(status="planned", kind="branch_update", cid="example--proj/12", **over):
    op = recovery.plan(contribution_id=cid, revision=3, kind=kind, policy_version="p",
                       reason_ids=["r-1"], target={"repository": "riseproject-upstreaming/proj",
                                                   "ref": "riscv64-dev", "expected_head": SHA_A},
                       proposed={"commit": "b" * 40}, now=NOW)
    op.update(status=status, **over)
    schemas.validate("operation", op)
    return op


def resolve_command(op, disposition="not-launched", reason="verified"):
    return commands.parse(f"/upstreaming resolve-operation operation={op['operation_id']} "
                          f'disposition={disposition} reason="{reason}"')


# The facts and arguments that establish every guard of a row.
ROW_FACTS = {
    "begin_effect": {"capacity_available", "contribution_not_paused", "final_check_passed"},
    "record_response": {"response_not_failed"},
    "record_failure": {"response_failed"},
    "confirm_by_discovery": {"resource_found"},
    "record_discovery": {"resource_not_found"},
}
ROW_VALUES = {
    "record_response": {"external_ids": {"run": 5}},
    "record_failure": {"external_ids": {"run": 5}},
    "confirm_by_discovery": {"discovery": {"result": "confirmed", "detail": "found"}},
    "record_discovery": {"discovery": {"result": "absent", "detail": "none"}},
}
DISPOSITIONS = {"resolve_confirmed": "confirmed", "resolve_failed": "failed",
                "resolve_not_launched": "not-launched"}


def take(edge, op=None, **over):
    op = op or operation(edge.source)
    kwargs = dict(now=NOW, facts=ROW_FACTS.get(edge.verb, set()),
                  values=ROW_VALUES.get(edge.verb))
    if edge.verb in DISPOSITIONS:
        kwargs.update(command=resolve_command(op, DISPOSITIONS[edge.verb]),
                      evidence=resolution_record(op, DISPOSITIONS[edge.verb]),
                      actor=OWNER, command_id="cmd-1")
    kwargs.update(over)
    return recovery.apply_operation(op, edge.verb, **kwargs)


class TestOperationTable(unittest.TestCase):
    def test_states_are_the_table_and_the_schema(self):
        self.assertEqual(recovery.STATUSES, tuple(lc.OPERATIONS))
        self.assertEqual(recovery.OPEN, {k for k, s in lc.OPERATIONS.items() if s.open})
        schema = json.loads((ROOT / "schemas/operation.schema.json").read_text())
        self.assertEqual(set(schema["properties"]["status"]["enum"]), set(lc.OPERATIONS))

    def test_every_guard_has_one_predicate(self):
        self.assertEqual(recovery.table_guards() - set(recovery.PREDICATES), set())
        self.assertEqual(set(recovery.PREDICATES) - recovery.table_guards(), set())
        self.assertEqual({f for pair in recovery.CONTRADICTORY_FACTS for f in pair}
                         - recovery.FACT_NAMES, set())

    def test_record_intent_is_planned(self):
        op = operation()
        self.assertEqual(op["status"], lc.OPERATION_INITIAL_STATE)
        self.assertEqual((op["discovery"], op["resolution"], op["external_ids"]), ([], None, {}))

    def test_every_row_is_taken_with_its_effects(self):
        edges = list(lc.table_edges(lc.OPERATIONS))
        self.assertEqual(len(edges), 14)
        for edge in edges:
            with self.subTest(source=edge.source, verb=edge.verb):
                out = take(edge)
                self.assertTrue(out.accepted, out.reason)
                new = out.operation
                self.assertEqual(new["status"], edge.target)
                self.assertEqual(new["updated_at"], NOW)
                sets = set(edge.transition.effects.sets)
                if "external_ids" in sets:
                    self.assertEqual(new["external_ids"], {"run": 5})
                if "discovery" in sets:
                    self.assertEqual(len(new["discovery"]), 1)
                if "resolution" in sets:
                    self.assertEqual(new["resolution"], {
                        "actor": OWNER, "disposition": DISPOSITIONS[edge.verb],
                        "evidence_id": f"resolution-{new['operation_id']}-9",
                        "command_id": "cmd-1"})
                for name in ("external_ids", "discovery", "resolution"):
                    if name not in sets:
                        self.assertEqual(new[name], operation(edge.source)[name])

    def test_every_row_is_refused_without_each_guard(self):
        for edge in lc.table_edges(lc.OPERATIONS):
            for fact in ROW_FACTS.get(edge.verb, set()):
                with self.subTest(verb=edge.verb, missing=fact):
                    out = take(edge, facts=ROW_FACTS[edge.verb] - {fact})
                    self.assertFalse(out.accepted)
                    self.assertEqual(out.operation, operation(edge.source))
            if edge.verb in DISPOSITIONS:
                op = operation(edge.source)
                disposition = DISPOSITIONS[edge.verb]
                other = next(d for d in DISPOSITIONS.values() if d != disposition)
                another = operation("planned", kind="ci_rerun")
                for name, over, why in (
                        ("none", {"evidence": None}, "resolution evidence record not found"),
                        ("kind", {"evidence": dict(resolution_record(op, disposition), kind="ci")},
                         "evidence is not a resolution record"),
                        ("operation", {"evidence": resolution_record(another, disposition)},
                         "resolution evidence names another operation"),
                        ("disposition", {"evidence": resolution_record(op, other)},
                         "resolution evidence states another disposition"),
                        ("command", {"command": resolve_command(another, disposition)},
                         "command does not target this operation")):
                    with self.subTest(verb=edge.verb, over=name):
                        out = take(edge, op, **over)
                        self.assertFalse(out.accepted)
                        self.assertEqual(out.reason, why)
                self.assertFalse(take(edge, op, command=resolve_command(op, other),
                                      evidence=resolution_record(op, other)).accepted)

    def test_rows_the_table_does_not_have_raise(self):
        for status, verb in (("uncertain", "begin_effect"), ("planned", "confirm_by_discovery"),
                             ("confirmed", "resolve_failed"), ("failed", "record_discovery")):
            with self.subTest(status=status, verb=verb), self.assertRaises(recovery.RecoveryError):
                recovery.apply_operation(operation(status), verb, now=NOW,
                                         facts=ROW_FACTS.get(verb, set()))
        edge = lc.find_edge("applying", "record_response", lc.OPERATIONS)
        with self.assertRaises(recovery.RecoveryError):
            take(edge, values={"discovery": {"result": "absent"}})
        with self.assertRaises(recovery.RecoveryError):
            take(edge, facts={"response_not_failed", "response_failed"})
        with self.assertRaises(recovery.RecoveryError):
            take(lc.find_edge("uncertain", "confirm_by_discovery", lc.OPERATIONS),
                 values={"discovery": {"result": "absent", "detail": ""}})

    def test_named_helpers_take_the_rows(self):
        op = recovery.mark_applying(operation(), NOW, facts=recovery.RECEIPT_FACTS)
        self.assertEqual(op["status"], "applying")
        self.assertEqual(recovery.mark_result(op, response_ok=False, external_ids=None,
                                              now=NOW)["status"], "failed")
        lost = recovery.mark_result(op, response_ok=None, external_ids=None, now=NOW)
        self.assertEqual(lost["status"], "uncertain")
        for result in ("absent", "unrelated"):
            self.assertEqual(recovery.record_discovery(lost, result, "", NOW)["status"], "uncertain")
        with self.assertRaises(recovery.RecoveryError):
            recovery.record_discovery(lost, "error", "", NOW)
        self.assertEqual(recovery.record_discovery(lost, "confirmed", "", NOW)["status"],
                         "confirmed")
        folded = recovery.fold_receipt(operation(), external_ids={"pr": 1}, detail="read back",
                                       now=NOW)
        self.assertEqual((folded["status"], folded["external_ids"], len(folded["discovery"])),
                         ("confirmed", {"pr": 1}, 1))
        with self.assertRaises(recovery.RecoveryError):
            recovery.mark_applying(operation(), NOW)  # no fact: refused

    def test_resolve_takes_the_one_row_of_the_disposition(self):
        for status in sorted(recovery.OPEN):
            for disposition, target in (("confirmed", "confirmed"), ("failed", "failed"),
                                        ("not-launched", "not_launched")):
                op = operation(status)
                done = recovery.resolve(op, resolve_command(op, disposition), actor=OWNER,
                                        command_id="c", now=NOW,
                                        evidence=resolution_record(op, disposition))
                self.assertEqual(done["status"], target)
        op = operation("uncertain")
        with self.assertRaisesRegex(recovery.RecoveryError, "evidence record not found"):
            recovery.resolve(op, resolve_command(op), actor=OWNER, command_id="c",
                             evidence=None, now=NOW)
        with self.assertRaisesRegex(recovery.RecoveryError, "states another disposition"):
            recovery.resolve(op, resolve_command(op), actor=OWNER, command_id="c",
                             evidence=resolution_record(op, "failed"), now=NOW)
        with self.assertRaisesRegex(recovery.RecoveryError, "already confirmed"):
            closed = operation("confirmed")
            recovery.resolve(closed, resolve_command(closed), actor=OWNER, command_id="c",
                             evidence=resolution_record(operation()), now=NOW)


class TestStoreFence(unittest.TestCase):
    def test_status_changes_only_along_rows(self):
        for before in lc.OPERATIONS:
            for after in lc.OPERATIONS:
                why = recovery.transition_problem(operation(before), operation(after))
                legal = after in recovery.reachable(before)
                with self.subTest(before=before, after=after):
                    self.assertEqual(why is None, legal)
        for end in ("confirmed", "failed", "not_launched"):
            self.assertEqual(recovery.reachable(end), {end})
        self.assertIsNone(recovery.transition_problem(None, operation("confirmed")))

    def test_the_state_diff_refuses_a_closed_operation_that_changes(self):
        import state
        from tests.helpers import git
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            git(repo, "init", "-q")
            git(repo, "config", "user.email", "t@example.com")
            git(repo, "config", "user.name", "t")
            op = operation("confirmed")
            path = repo / state.record_path("operations", op)
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps(op))
            git(repo, "add", "-A")
            git(repo, "commit", "-qm", "base")
            base = git(repo, "rev-parse", "HEAD").strip()
            path.write_text(json.dumps(dict(op, status="planned")))
            git(repo, "commit", "-qam", "candidate")
            report = state.validate_state_diff(repo, base, "HEAD", POLICY)
            self.assertTrue(any("cannot become planned" in p for p in report.problems),
                            report.problems)


# --------------------------------------------------------------------------
# Single write path of an operation's status

# Status values only an operation has.
OPERATION_ONLY = frozenset(recovery.STATUSES) - {"confirmed", "failed"}
# Names that hold a receipt or a report, never an operation.
RECEIPT_NAMES = {"plan"}


def status_writes(path: Path) -> list[str]:
    """Places where a module writes the status of an operation."""
    found = []
    tree = ast.parse(path.read_text(), filename=str(path))
    for node in ast.walk(tree):
        where = f"{path.name}:{getattr(node, 'lineno', 0)}"
        targets = node.targets if isinstance(node, ast.Assign) else \
            [node.target] if isinstance(node, (ast.AugAssign, ast.AnnAssign)) else []
        for target in targets:
            for sub in ast.walk(target):
                if isinstance(sub, ast.Subscript) and isinstance(sub.slice, ast.Constant) \
                        and sub.slice.value == "status":
                    found.append(f"{where}: ['status'] is assigned")
        if isinstance(node, ast.Call):
            name = node.func.id if isinstance(node.func, ast.Name) else \
                node.func.attr if isinstance(node.func, ast.Attribute) else ""
            first = node.args[0] if node.args else None
            receipt = isinstance(first, ast.Name) and first.id in RECEIPT_NAMES
            if name in ("dict", "update", "replace", "setdefault") and not receipt \
                    and "status" in {k.arg for k in node.keywords}:
                found.append(f"{where}: {name}(..., status=...)")
            if name in ("setdefault", "__setitem__") and isinstance(first, ast.Constant) \
                    and first.value == "status":
                found.append(f"{where}: .{name}('status')")
            if name == "validate" and isinstance(first, ast.Constant) and first.value == "operation" \
                    and len(node.args) > 1 and not isinstance(node.args[1], ast.Name):
                found.append(f"{where}: an operation is built and validated")
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                if isinstance(key, ast.Constant) and key.value == "status":
                    if any(k is None for k in node.keys):
                        found.append(f"{where}: a record is copied with its status replaced")
                    elif isinstance(value, ast.Constant) and value.value in OPERATION_ONLY:
                        found.append(f"{where}: a status {value.value!r} is written")
    return found


def pipeline_modules() -> list[Path]:
    return sorted(p for p in (*ROOT.glob("*.py"), *ROOT.glob("scripts/*.py")))


class TestSingleWritePath(unittest.TestCase):
    def test_only_the_operation_engine_writes_an_operation_status(self):
        offenders = [w for path in pipeline_modules() if path.name != "recovery.py"
                     for w in status_writes(path)]
        self.assertEqual(offenders, [])

    def test_the_scan_finds_each_kind_of_write(self):
        samples = ('op["status"] = "failed"', 'new = dict(op, status="planned")',
                   'op.update(status="confirmed")', 'new = {**op, "status": "failed"}',
                   'op = {"operation_id": "x", "status": "uncertain"}',
                   'op.setdefault("status", "planned")',
                   'schemas.validate("operation", dict(op, x=1))')
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sample.py"
            for sample in samples:
                path.write_text(sample + "\n")
                with self.subTest(sample=sample):
                    self.assertEqual(len(status_writes(path)), 1)
            path.write_text('report = {"status": "confirmed"}\nx = dict(plan, status="provisioned")\n'
                            'schemas.validate("operation", op)\nok = op["status"] == "planned"\n')
            self.assertEqual(status_writes(path), [])


# --------------------------------------------------------------------------
# Fork provisioning: the rows the controller takes itself, with no operation

FORK = "riseproject-upstreaming/proj"


def provisioning_record(**over):
    """A bound request in `queued.provisioning`: it names no fork yet."""
    rec = contribution(phase="queued", activity="provisioning", fork=None)
    rec.update(over)
    return rec


def outcome(rec, status="provisioned", failure=None, **over):
    """The outcome of the provisioning pass for ``rec`` as the controller
    folds it: a provisioned one carries the reconciler's own read of the fork
    and the development branch."""
    out = {"contribution_id": rec["contribution_id"], "revision": rec["revision"],
           "base_sha": rec["upstream"]["base_sha"], "status": status, "failure": failure,
           "run_id": "77"}
    if status == "provisioned":
        out["read"] = {"repository_id": 2, "name": FORK, "parent_id": 1, "head_sha": SHA_C}
    out.update(over)
    return out


def inputs(at=T, ok=True, comments=(), provisions=None):
    return controller.Inputs(now=at, pressure=capacity.Pressure(ok=ok), comments=list(comments),
                             provisions=provisions or {})


def tick(rec, operations, at=T, ok=True, comments=(), provisions=None):
    i = inputs(at, ok, comments, provisions)
    return controller.tick(contributions={"c": copy.deepcopy(rec)},
                           operations=copy.deepcopy(operations), consumed={}, projects={},
                           policy=POLICY, inputs=i)


def staged(result, kind):
    return [r for k, r in result.staged if k == kind]


def fold(rec, out, at=T, operations=None):
    """One tick that folds the outcome ``out`` of the pass for ``rec``."""
    return tick(rec, operations or {}, at, provisions={rec["contribution_id"]: out})


def paused(rec):
    return dict(rec, paused=True, paused_at=NOW, paused_by="human", paused_reason="x")


def waiting(kind, counter, **over):
    """A record in the provisioning wait with the pending action ``kind``."""
    return provisioning_record(activity="waiting_human", pending_human_action={
        "kind": kind, "requested_at": NOW, "reminded_at": None, "escalated_at": None,
        "counter": counter}, **over)


class TestProvisioningBegins(unittest.TestCase):
    def idle(self, **over):
        return contribution(phase="queued", activity="idle", fork=None, **over)

    def test_a_bound_request_begins_provisioning_without_an_operation(self):
        rec = self.idle()
        result = tick(rec, {})
        [event] = staged(result, "events")
        self.assertEqual((event["kind"], event["cause"]),
                         ("begin_provisioning", {"type": "tick", "id": f"tick-r{rec['revision']}"}))
        self.assertFalse(event["revision_bumped"])
        [begun] = staged(result, "contributions")
        self.assertEqual(engine.state_key(begun), "queued.provisioning")
        self.assertEqual((begun["fork"], begun["active_operation_id"], begun["revision"]),
                         (None, None, rec["revision"]))
        # No operation is planned and nothing is launched: the pass of a
        # later run creates the fork from the committed state.
        self.assertEqual(staged(result, "operations"), [])
        self.assertEqual(result.report["provisioning"], [])
        self.assertNotIn("provision_requests", result.report)

    def test_not_begun_while_paused_unbound_or_with_an_open_operation(self):
        op = operation("planned")
        unbound = self.idle()
        unbound["upstream"] = dict(unbound["upstream"], repository_id=None, base_sha=None)
        for name, rec, ops, why in (
                ("paused", paused(self.idle()), {}, "contribution is paused"),
                ("open operation", self.idle(active_operation_id=op["operation_id"]),
                 {op["operation_id"]: op}, f"operation {op['operation_id']} is open"),
                ("unbound", unbound, {}, "upstream identity and base not bound")):
            with self.subTest(case=name):
                result = tick(rec, ops)
                self.assertEqual((staged(result, "events"), staged(result, "contributions")),
                                 ([], []))
                [deferred] = result.report["deferred"]
                self.assertIn(why, deferred["why"])

    def test_an_outcome_is_not_folded_in_the_tick_that_begins(self):
        rec = self.idle()
        result = fold(rec, outcome(rec))
        self.assertEqual([e["kind"] for e in staged(result, "events")], ["begin_provisioning"])
        self.assertEqual(result.report["provisioning"],
                         [{"contribution": rec["contribution_id"], "status": "provisioned",
                           "failure": None, "folded": False}])
        self.assertIsNone(staged(result, "contributions")[-1]["fork"])


class TestProvisioningFold(unittest.TestCase):
    HOSTILE = "@everyone **pwned** [x](https://evil.example) " + "<!-- -->" * 80

    def test_a_provisioned_outcome_takes_provision_fork(self):
        rec = provisioning_record()
        rec["budget"] = dict(rec["budget"], fork_provisioning=2)
        result = fold(rec, outcome(rec))
        self.assertEqual(result.report["provisioning"],
                         [{"contribution": rec["contribution_id"], "status": "provisioned",
                           "failure": None, "folded": True}])
        event = staged(result, "events")[0]
        self.assertEqual((event["kind"], event["cause"]),
                         ("provision_fork", {"type": "tick", "id": f"provision-r{rec['revision']}-3"}))
        self.assertEqual({k: event["details"][k] for k in ("to_state", "fork", "head", "reused")},
                         {"to_state": "planning.idle", "fork": FORK, "head": SHA_C,
                          "reused": False})
        self.assertFalse(event["revision_bumped"])
        provisioned = staged(result, "contributions")[0]
        self.assertEqual(engine.state_key(provisioned), "planning.idle")
        self.assertEqual(provisioned["fork"], {"repository_id": 2, "name": FORK,
                                               "head_ref": "riscv64-dev", "head_sha": SHA_C,
                                               "pr_number": None})
        # The row starts `fork_provisioning` again, and no operation exists.
        self.assertEqual(provisioned["budget"]["fork_provisioning"], 0)
        self.assertEqual(provisioned["revision"], rec["revision"])
        self.assertEqual(staged(result, "operations"), [])
        # Planning is requested only now that the fork exists.
        self.assertEqual([e["kind"] for e in staged(result, "events")][1:], ["dispatch_planning"])
        self.assertEqual(staged(result, "contributions")[-1]["fork"], provisioned["fork"])

    def test_a_recorded_fork_is_kept_with_its_head_and_pr(self):
        rec = contribution(phase="queued", activity="provisioning")
        rec["fork"] = dict(rec["fork"], pr_number=4)
        out = outcome(rec)
        out["read"] = dict(out["read"], head_sha=SHA_A)
        result = fold(rec, out)
        event = staged(result, "events")[0]
        self.assertEqual((event["kind"], event["details"]["reused"], event["details"]["head"]),
                         ("provision_fork", True, SHA_A))
        self.assertEqual(staged(result, "contributions")[0]["fork"], rec["fork"])
        # Another repository at the name is not the recorded fork.
        other = outcome(rec)
        other["read"] = dict(other["read"], repository_id=9)
        result = fold(rec, other)
        [event] = staged(result, "events")
        self.assertEqual((event["kind"], event["details"]["failure"]),
                         ("record_provisioning_failure", "readback"))

    def test_an_outcome_the_controller_cannot_read_back_is_a_temporary_failure(self):
        rec = provisioning_record()
        good = outcome(rec)["read"]
        for name, read in (("no read", None),
                           ("another head", dict(good, head_sha=SHA_A)),
                           ("another parent", dict(good, parent_id=7)),
                           ("another name", dict(good, name="riseproject-upstreaming/other")),
                           ("no repository id", dict(good, repository_id=None)),
                           ("no head", dict(good, head_sha=None))):
            with self.subTest(case=name):
                out = outcome(rec)
                if read is None:
                    del out["read"]
                else:
                    out["read"] = read
                result = fold(rec, out)
                self.assertEqual(result.report["provisioning"],
                                 [{"contribution": rec["contribution_id"], "status": "temporary",
                                   "failure": "readback", "folded": True}])
                [event] = staged(result, "events")
                self.assertEqual((event["kind"], event["details"]["failure"]),
                                 ("record_provisioning_failure", "readback"))
                [kept] = staged(result, "contributions")
                self.assertEqual((engine.state_key(kept), kept["fork"]),
                                 ("queued.provisioning", None))

    def test_temporary_failures_are_counted_until_fork_provisioning_is_exhausted(self):
        limit = lc.budget_limit("fork_provisioning", POLICY)
        self.assertEqual(limit, 3)
        rec = provisioning_record()
        for attempt in range(1, limit + 1):
            result = fold(rec, outcome(rec, "temporary", "token"))
            [event] = staged(result, "events")
            self.assertEqual((event["kind"], event["cause"]["id"]),
                             ("record_provisioning_failure",
                              f"provision-r{rec['revision']}-{attempt}"))
            self.assertEqual({k: event["details"][k] for k in ("charged", "failure", "attempt")},
                             {"charged": ["fork_provisioning"], "failure": "token",
                              "attempt": attempt})
            [rec] = staged(result, "contributions")
            self.assertEqual((engine.state_key(rec), rec["budget"]["fork_provisioning"],
                              rec["pending_human_action"]),
                             ("queued.provisioning", attempt, None))
        # The next temporary failure waits for a human, and names the counter.
        result = fold(rec, outcome(rec, "temporary", "unconfirmed"))
        self.assertEqual(result.report["provisioning"],
                         [{"contribution": rec["contribution_id"], "status": "temporary",
                           "failure": "unconfirmed", "folded": True}])
        [event] = staged(result, "events")
        self.assertEqual((event["kind"], event["cause"]["type"]),
                         ("require_provisioning_intervention", "tick"))
        self.assertEqual({k: event["details"][k] for k in ("failure", "attempts")},
                         {"failure": "unconfirmed", "attempts": limit})
        [wait] = staged(result, "contributions")
        self.assertEqual(engine.state_key(wait), "queued.waiting_human")
        self.assertEqual((wait["pending_human_action"]["kind"],
                          wait["pending_human_action"]["counter"]),
                         (lc.PROVISIONING_EXHAUSTED, "fork_provisioning"))
        self.assertEqual(wait["budget"]["fork_provisioning"], limit)
        # The wait is left only by its rows: a later outcome is not folded.
        late = fold(wait, outcome(wait), T + timedelta(hours=1))
        self.assertEqual((staged(late, "events"), late.report["provisioning"][0]["folded"]),
                         ([], False))

    def test_a_definite_failure_waits_at_once(self):
        rec = provisioning_record()
        result = fold(rec, outcome(rec, "failed", "branch_conflict", reason="unexpected work"))
        self.assertEqual(result.report["provisioning"],
                         [{"contribution": rec["contribution_id"], "status": "failed",
                           "failure": "branch_conflict", "folded": True}])
        [event] = staged(result, "events")
        self.assertEqual((event["kind"], event["cause"]["type"], event["details"]["failure"]),
                         ("require_provisioning_intervention", "tick", "branch_conflict"))
        [wait] = staged(result, "contributions")
        self.assertEqual(engine.state_key(wait), "queued.waiting_human")
        self.assertEqual((wait["pending_human_action"]["kind"],
                          wait["pending_human_action"]["counter"]),
                         (lc.PROVISIONING_FAILED, None))
        # A definite failure is not charged.
        self.assertEqual(wait["budget"].get("fork_provisioning", 0), 0)
        self.assertEqual(staged(result, "operations"), [])
        self.assertEqual(controller.reminder_details(wait, {}), {
            "pending_human_action": lc.PROVISIONING_FAILED, "requested_at": NOW,
            "previous_reminder_at": None})

    def test_an_unknown_code_is_closed_and_the_reason_is_never_stored(self):
        rec = provisioning_record()
        result = fold(rec, outcome(rec, "failed", "../../x", reason=self.HOSTILE,
                                   clash={"case": "not_a_fork", "fork": "@everyone"}))
        [event] = staged(result, "events")
        self.assertEqual(event["details"]["failure"], "other")
        self.assertNotIn("clash", event["details"])
        result2 = fold(rec, outcome(rec, "temporary", "<script>", reason=self.HOSTILE))
        [event2] = staged(result2, "events")
        self.assertEqual(event2["details"]["failure"], "error")
        stored = json.dumps(result.staged) + json.dumps(result2.staged)
        for fragment in ("@everyone", "pwned", "evil.example", "../../x", "<script>"):
            self.assertNotIn(fragment, stored)

    def test_an_outcome_that_does_not_name_the_record_is_not_folded(self):
        rec = provisioning_record()
        cases = {
            "another revision": (rec, outcome(rec, revision=rec["revision"] + 1)),
            "another base": (rec, outcome(rec, base_sha=SHA_A)),
            "refused": (rec, outcome(rec, "refused")),
            "unknown status": (rec, outcome(rec, "exploded")),
            "not in queued.provisioning": (waiting(lc.PROVISIONING_FAILED, None),
                                           outcome(rec, "failed", "settings")),
        }
        for name, (record, out) in cases.items():
            with self.subTest(case=name):
                result = fold(record, out)
                self.assertEqual((staged(result, "events"), staged(result, "contributions"),
                                  staged(result, "operations")), ([], [], []))
                self.assertEqual(result.report["provisioning"],
                                 [{"contribution": rec["contribution_id"], "status": out["status"],
                                   "failure": out["failure"], "folded": False}])

    def test_an_outcome_is_not_folded_while_the_upstream_is_unread(self):
        rec = provisioning_record()
        res = controller.TickResult()
        res.report["provisioning"] = []
        controller._fold_provisioning(rec, outcome(rec), {"c": rec}, {}, res, NOW, POLICY,
                                      blocked=True)
        self.assertEqual((res.staged, res.report["provisioning"][0]["folded"]), ([], False))

    def test_no_row_is_taken_while_paused(self):
        rec = paused(provisioning_record())
        for out in (outcome(rec), outcome(rec, "temporary", "read"),
                    outcome(rec, "failed", "settings")):
            with self.subTest(status=out["status"]):
                result = fold(rec, out)
                self.assertEqual((staged(result, "events"), staged(result, "contributions")),
                                 ([], []))
                self.assertFalse(result.report["provisioning"][0]["folded"])
                self.assertIn({"contribution": rec["contribution_id"],
                               "why": "contribution is paused"}, result.report["deferred"])
        for facts in ({"provisioning_blocked"}, {"provisioning_failed_temporarily"}):
            self.assertIn("paused", refusal(rec, "require_provisioning_intervention",
                                            policy=POLICY, now=NOW, facts=facts))

    def test_the_rows_need_their_facts(self):
        rec = provisioning_record()
        self.assertIn("read both back", refusal(rec, "provision_fork", policy=POLICY, now=NOW))
        self.assertIsNotNone(refusal(rec, "record_provisioning_failure", policy=POLICY, now=NOW))
        self.assertIsNotNone(refusal(rec, "require_provisioning_intervention", policy=POLICY,
                                     now=NOW))
        # A temporary failure takes the intervention only once the budget is spent.
        self.assertIsNotNone(refusal(rec, "require_provisioning_intervention", policy=POLICY,
                                     now=NOW, facts={"provisioning_failed_temporarily"}))

    def test_an_open_operation_from_the_removed_workflow_is_closed_and_released(self):
        for status in ("planned", "applying"):
            with self.subTest(status=status):
                op = operation(status, kind="fork_provision")
                rec = contribution(phase="queued", activity="idle", fork=None,
                                   active_operation_id=op["operation_id"])
                result = tick(rec, {op["operation_id"]: op})
                [closed] = staged(result, "operations")
                self.assertEqual((closed["operation_id"], closed["status"]),
                                 (op["operation_id"], "failed"))
                self.assertIsNone(recovery.transition_problem(op, closed))
                self.assertEqual(result.report["provisioning"],
                                 [{"contribution": rec["contribution_id"],
                                   "operation_id": op["operation_id"],
                                   "closed": "no workflow provisions the fork"}])
                records = staged(result, "contributions")
                self.assertIsNone(records[0]["active_operation_id"])
                # Released, it fences nothing: provisioning begins in the same tick.
                self.assertEqual([e["kind"] for e in staged(result, "events")],
                                 ["begin_provisioning"])
                self.assertEqual(engine.state_key(records[-1]), "queued.provisioning")
        # An operation of that kind whose effect is unknown, or that closed,
        # is left as it is.
        for status in ("uncertain", "confirmed", "failed", "not_launched"):
            op = operation(status, kind="fork_provision")
            result = tick(provisioning_record(), {op["operation_id"]: op})
            self.assertEqual((staged(result, "operations"), result.report["provisioning"]),
                             ([], []))


class TestProvisioningReadback(unittest.TestCase):
    """The reconciler reads the fork and the development branch itself before
    the controller takes `provision_fork`."""

    class Api:
        def __init__(self, head=SHA_C, parent=1, missing=()):
            self.head, self.parent, self.missing, self.calls = head, parent, missing, []

        def get(self, path):
            self.calls.append(path)
            if any(path.endswith(m) for m in self.missing):
                raise collect.CollectError(f"GET {path}: HTTP 404")
            if path.endswith("/branches/riscv64-dev"):
                return {"name": "riscv64-dev", "commit": {
                    "sha": self.head, "commit": {"tree": {"sha": "d" * 40}}, "parents": []}}
            return {"id": 2, "full_name": FORK, "fork": True, "parent": {"id": self.parent},
                    "default_branch": "main", "archived": False}

    def reported(self, rec, **over):
        out = outcome(rec, **over)
        out.pop("read", None)
        return out

    def test_the_read_is_of_the_fork_of_the_bound_upstream(self):
        rec = provisioning_record()
        api = self.Api()
        out = reconcile.read_provision(api, self.reported(rec), rec)
        self.assertEqual(out["read"], {"repository_id": 2, "name": FORK, "parent_id": 1,
                                       "head_sha": SHA_C})
        self.assertEqual(api.calls, [f"/repos/{FORK}", f"/repos/{FORK}/branches/riscv64-dev"])

    def test_a_failed_read_or_a_failed_pass_adds_no_read(self):
        rec = provisioning_record()
        for missing in ((f"/repos/{FORK}",), ("/branches/riscv64-dev",)):
            out = reconcile.read_provision(self.Api(missing=missing), self.reported(rec), rec)
            self.assertNotIn("read", out)
        for status, failure in (("failed", "settings"), ("temporary", "token")):
            api = self.Api()
            reported = self.reported(rec, status=status, failure=failure)
            self.assertEqual(reconcile.read_provision(api, reported, rec), reported)
            self.assertEqual(api.calls, [])

    def reconcile_tick(self, rec, api, provision):
        snap = reconcile.Snapshot({"c": rec}, {}, {}, {}, {})
        original = collect.repository
        try:
            collect.repository = lambda a, name: {"id": 2, "full_name": name, "parent_id": 1}
            return reconcile.tick(api, snap, policy=POLICY, now=T, publications=[],
                                  pressure=capacity.Pressure(ok=True), provision=provision,
                                  observe=False)
        finally:
            collect.repository = original

    def test_the_tick_folds_the_outcome_on_its_own_read(self):
        rec = provisioning_record()
        result = self.reconcile_tick(rec, self.Api(), self.reported(rec))
        self.assertEqual(result.report["provisioning"],
                         [{"contribution": rec["contribution_id"], "status": "provisioned",
                           "failure": None, "folded": True}])
        self.assertEqual(staged(result, "events")[0]["kind"], "provision_fork")
        self.assertEqual(staged(result, "contributions")[-1]["fork"]["name"], FORK)
        self.assertEqual(staged(result, "operations"), [])

    def test_a_branch_that_is_not_at_the_base_is_not_provisioned(self):
        rec = provisioning_record()
        for api in (self.Api(head=SHA_A), self.Api(parent=7),
                    self.Api(missing=("/branches/riscv64-dev",))):
            result = self.reconcile_tick(rec, api, self.reported(rec))
            [event] = staged(result, "events")
            self.assertEqual((event["kind"], event["details"]["failure"]),
                             ("record_provisioning_failure", "readback"))

    def test_no_outcome_or_one_of_an_unknown_request_folds_nothing(self):
        rec = provisioning_record()
        for provision in (None, "text", self.reported(rec, contribution_id="other--proj/1")):
            result = self.reconcile_tick(rec, self.Api(), provision)
            self.assertEqual((result.report["provisioning"], staged(result, "events")), ([], []))

    def test_the_outcome_file_is_read_only_when_it_is_one(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "outcome.json"
            self.assertIsNone(reconcile._provision_outcome(None))
            self.assertIsNone(reconcile._provision_outcome(str(path)))
            path.write_text("not json")
            self.assertIsNone(reconcile._provision_outcome(str(path)))
            path.write_text("[1]")
            self.assertIsNone(reconcile._provision_outcome(str(path)))
            path.write_text(json.dumps({"status": "temporary"}))
            self.assertEqual(reconcile._provision_outcome(str(path)), {"status": "temporary"})


# --------------------------------------------------------------------------
# Every wait of provisioning has a human exit


def exhausted_wait():
    """Temporary failures until `fork_provisioning` is exhausted: the record
    in `queued.waiting_human`."""
    rec, at = provisioning_record(), T
    while engine.state_key(rec) != "queued.waiting_human":
        at += timedelta(minutes=5)
        rec = staged(fold(rec, outcome(rec, "temporary", "token"), at), "contributions")[-1]
    return rec, at


def human(text, cid=50):
    return {"issue_number": 12, "comment": {"id": cid, "user": dict(OWNER), "created_at": NOW,
                                            "body": text}}


def command_tick(rec, ops, at, text):
    """One tick that applies the command ``text`` from the tracking issue."""
    result = tick(rec, ops, at, comments=[human(text)])
    [receipt] = staged(result, "commands")
    ops = dict(ops)
    for op in staged(result, "operations"):
        ops[op["operation_id"]] = op
    records = staged(result, "contributions")
    return receipt, (records[-1] if records else rec), ops, result


class TestProvisioningWaitExits(unittest.TestCase):
    def waits(self):
        """Every wait of provisioning the pipeline reaches."""
        rec, _at = exhausted_wait()
        yield "fork_provisioning exhausted", rec, "fork_provisioning"
        failed = provisioning_record()
        folded = fold(failed, outcome(failed, "failed", "fork_mismatch"))
        yield "definite failure", staged(folded, "contributions")[-1], None

    def test_every_provisioning_wait_has_a_human_exit(self):
        for name, rec, counter in self.waits():
            with self.subTest(wait=name):
                self.assertEqual(engine.state_key(rec), "queued.waiting_human")
                self.assertEqual(rec["pending_human_action"]["counter"], counter)
                resume = f'/upstreaming resume revision={rec["revision"]} reason="x"'
                receipt, resumed, ops, result = command_tick(rec, {}, T + timedelta(days=1),
                                                             resume)
                self.assertEqual(receipt["result"], "accepted", receipt)
                # The resume returns to `queued.idle`, and the same tick begins
                # provisioning again, with no operation.
                self.assertEqual([e["kind"] for e in staged(result, "events")],
                                 ["resume_provisioning", "begin_provisioning"])
                self.assertEqual([engine.state_key(r) for r in staged(result, "contributions")],
                                 ["queued.idle", "queued.provisioning"])
                self.assertEqual(resumed["revision"], rec["revision"] + 1)
                self.assertIsNone(resumed["pending_human_action"])
                self.assertEqual(resumed["budget"].get("fork_provisioning", 0), 0)
                self.assertEqual(ops, {})
                # The next pass is folded at the new revision only.
                old = fold(resumed, outcome(rec))
                self.assertEqual((staged(old, "events"), old.report["provisioning"][0]["folded"]),
                                 ([], False))
                new = fold(resumed, outcome(resumed))
                self.assertEqual(staged(new, "events")[0]["kind"], "provision_fork")
                # Paused in the wait: one resume clears the flag, the next one
                # leaves the wait.
                held = apply_command(rec, commands.parse('/upstreaming pause reason="x"'),
                                     policy_=POLICY).record
                first = apply_command(held, commands.parse(resume), policy_=POLICY)
                self.assertEqual((first.accepted, first.verb), (True, "resume_pause"))
                second = apply_command(first.record, commands.parse(
                    f'/upstreaming resume revision={first.record["revision"]} reason="x"'),
                    policy_=POLICY)
                self.assertEqual((second.accepted, second.verb), (True, "resume_provisioning"))
                self.assertEqual(engine.state_key(second.record), "queued.idle")
                park = apply_command(rec, commands.parse('/upstreaming park reason="x"'),
                                     policy_=POLICY)
                self.assertTrue(park.accepted, park.reason)
                self.assertEqual(engine.state_key(park.record), "parked.idle")

    def test_the_resume_restarts_only_the_counter_the_wait_names(self):
        rec, _at = exhausted_wait()
        cmd = commands.parse(f'/upstreaming resume revision={rec["revision"]} reason="fixed"')
        out = apply_command(rec, cmd, policy_=POLICY)
        self.assertEqual((out.accepted, out.verb), (True, "resume_provisioning"), out.reason)
        self.assertEqual(out.restarted, {"counter": "fork_provisioning",
                                         "count": lc.budget_limit("fork_provisioning", POLICY)})
        self.assertEqual(out.record["budget"]["fork_provisioning"], 0)
        failed = waiting(lc.PROVISIONING_FAILED, None)
        failed["budget"] = dict(failed["budget"], fork_provisioning=2)
        out = apply_command(failed, commands.parse(
            f'/upstreaming resume revision={failed["revision"]} reason="fixed"'), policy_=POLICY)
        self.assertEqual((out.accepted, out.verb), (True, "resume_provisioning"), out.reason)
        self.assertEqual(out.record["budget"]["fork_provisioning"], 2)

    def test_a_stale_wait_is_resumed_and_reminded_like_a_fresh_one(self):
        # However long the wait of provisioning lasted, its resume returns
        # to `queued.idle` by `resume_provisioning`, and no operation fences
        # it or `park`.
        rec, _at = exhausted_wait()
        stale = T + timedelta(days=60)
        [reminder] = staged(tick(rec, {}, stale), "events")
        self.assertEqual((reminder["kind"], reminder["details"]["pending_human_action"]),
                         ("record_reminder", lc.PROVISIONING_EXHAUSTED))
        self.assertNotIn("operation", reminder["details"])
        out = apply_command(rec, commands.parse(
            f'/upstreaming resume revision={rec["revision"]} reason="x"'), policy_=POLICY,
            now=stale.isoformat())
        self.assertEqual((out.accepted, out.verb), (True, "resume_provisioning"), out.reason)
        park = apply_command(rec, commands.parse('/upstreaming park reason="x"'), policy_=POLICY,
                             now=stale.isoformat())
        self.assertTrue(park.accepted, park.reason)


class TestSilentPushedHead(unittest.TestCase):
    """A head pushed to a development PR that was not created at it gets one
    CI bootstrap when GitHub started no workflow run for it."""

    def run_tick(self, rec, ops, *, silent, minutes):
        i = inputs(T + timedelta(minutes=minutes))
        if silent:
            i.ci_silent_heads = {rec["contribution_id"]: rec["fork"]["head_sha"]}
        return controller.tick(contributions={"c": copy.deepcopy(rec)},
                               operations=copy.deepcopy(ops), consumed={}, projects={},
                               policy=POLICY, inputs=i)

    def world(self):
        rec = contribution(activity="waiting_ci", updated_at=NOW)
        created = operation("confirmed", kind="dev_pr_create")
        created["target"]["expected_head"] = SHA_C
        return rec, {created["operation_id"]: created}

    def test_a_silent_pushed_head_is_bootstrapped_once_after_the_wait(self):
        rec, ops = self.world()
        self.assertEqual(staged(self.run_tick(rec, ops, silent=False, minutes=60), "operations"),
                         [])
        early = controller.CI_BOOTSTRAP_MINUTES - 1
        self.assertEqual(staged(self.run_tick(rec, ops, silent=True, minutes=early),
                                "operations"), [])
        result = self.run_tick(rec, ops, silent=True, minutes=controller.CI_BOOTSTRAP_MINUTES)
        [planned] = staged(result, "operations")
        self.assertEqual(planned["kind"], "dev_pr_update")
        self.assertEqual(planned["reason_ids"], [f"ci-bootstrap-event-v2:{SHA_A}"])
        self.assertEqual(planned["target"]["expected_head"], SHA_A)
        # Confirmed, it is never planned again for the head.
        ops[planned["operation_id"]] = dict(planned, status="confirmed")
        self.assertEqual(staged(self.run_tick(rec, ops, silent=True, minutes=600),
                                "operations"), [])


class TestBranchDiscovery(unittest.TestCase):
    def observe(self, op, head):
        from unittest import mock

        import observe_ci
        rec = contribution(activity="waiting_ci")
        operations = {op["operation_id"]: op}
        with mock.patch("observe_ci.collect.branch_head", return_value={"head": head}), \
                mock.patch("observe_ci.collect.development_review_feedback", return_value=None), \
                mock.patch("observe_ci.collect.ci_snapshot", side_effect=collect.CollectError("x")):
            try:
                observe_ci.observe(object(), contributions={"c": rec}, operations=operations,
                                   contracts={}, policy=POLICY, now=NOW)
            except Exception:
                pass
        return operations[op["operation_id"]]

    def test_uncertain_and_applying_branch_operations_are_discovered(self):
        for status in ("uncertain", "applying"):
            with self.subTest(status=status):
                found = self.observe(operation(status), "b" * 40)
                self.assertEqual(found["status"], "confirmed")
                self.assertEqual([d["result"] for d in found["discovery"]], ["confirmed"])
                absent = self.observe(operation(status), SHA_A)
                self.assertEqual((absent["status"], absent["discovery"][-1]["result"]),
                                 ("uncertain", "absent"))
        self.assertEqual(self.observe(operation("planned"), "b" * 40)["status"], "planned")

    def test_a_stored_applying_operation_lost_its_response_and_is_not_pushed_again(self):
        # A branch operation an earlier pipeline stored as `applying` lost
        # its response: the observation takes `record_response` and
        # discovers, and nothing pushes.
        before = operation("applying")
        found = self.observe(copy.deepcopy(before), "b" * 40)
        self.assertEqual(found["status"], "confirmed")
        self.assertIsNone(recovery.transition_problem(before, found))
        self.assertEqual((found["proposed"], found["target"]), (before["proposed"], before["target"]))


class TestFiresBindings(unittest.TestCase):
    def test_each_binding_names_operation_rows_of_its_state(self):
        for (state, kind), fires in recovery.FIRES.items():
            self.assertIn(kind, json.loads(
                (ROOT / "schemas/operation.schema.json").read_text())["properties"]["kind"]["enum"])
            for status, verbs in fires.items():
                self.assertIn(status, ("confirmed", "failed"))
                for verb in verbs:
                    edge = lc.find_edge(state, verb)
                    self.assertEqual(edge.transition.trigger, lc.Trigger.OPERATION)
                    self.assertIn(verb, engine.PIPELINE_VERBS)

    def test_the_development_pr_operation_fires_only_its_confirmation(self):
        # The PR of a published head is opened before CI is awaited (in the
        # CI wait too, for a loaded record that waits without one); the CI
        # bootstrap of a recorded PR runs in the CI wait.
        for state, kind in (("development.fix_needed", "dev_pr_create"),
                            ("development.agent_running", "dev_pr_create"),
                            ("development.waiting_ci", "dev_pr_create"),
                            ("development.waiting_ci", "dev_pr_update")):
            self.assertEqual(recovery.FIRES[(state, kind)],
                             {"confirmed": ("confirm_development_pr",)})
        self.assertNotIn(("dev_pr_create", "confirmed"), controller.RESOLUTION_FIRES)


# --------------------------------------------------------------------------
# The fence of an open operation and resolve-operation


class TestOpenOperationFence(unittest.TestCase):
    def test_park_and_refresh_name_the_open_operation(self):
        for status in sorted(recovery.OPEN):
            op = operation(status)
            ops = {op["operation_id"]: op}
            cases = [
                (contribution(activity="waiting_ci"), '/upstreaming park reason="x"'),
                (contribution(activity="waiting_ci"), '/upstreaming refresh revision=0 reason="x"'),
            ]
            for rec, text in cases:
                with self.subTest(status=status, state=engine.state_key(rec), command=text):
                    out = apply_command(rec, commands.parse(text), operations=ops, policy_=POLICY)
                    self.assertFalse(out.accepted)
                    self.assertIn(op["operation_id"], out.reason)
            # A resume of a long pause clears the flag and nothing else: the
            # operation stays open and no planning runs again.
            paused = contribution(activity="fix_needed", paused=True,
                                  paused_at="2026-10-01T00:00:00+00:00", paused_by="human",
                                  paused_reason="x")
            out = apply_command(paused, commands.parse('/upstreaming resume revision=0 reason="x"'),
                                operations=ops, policy_=POLICY)
            self.assertEqual((out.accepted, out.verb), (True, "resume_pause"))
            self.assertEqual(engine.state_key(out.record), "development.fix_needed")
            self.assertIsNone(out.record["refresh"])
            closed = dict(op, status="confirmed")
            out = apply_command(contribution(activity="waiting_ci"),
                                commands.parse('/upstreaming park reason="x"'),
                                operations={op["operation_id"]: closed}, policy_=POLICY)
            self.assertTrue(out.accepted, out.reason)

    def test_no_second_writer_while_an_operation_is_open(self):
        rec, identity = holding_task(contribution(activity="waiting_ci",
                                                  active_operation_id="op-" + "1" * 24))
        why = lc.publication_check(rec, expected_revision=0, expected_head=SHA_A,
                                   observed_head=SHA_A, ref="riscv64-dev",
                                   repository="riseproject-upstreaming/proj", **identity)
        self.assertIn("another writer operation", why)


class TestResolveOperation(unittest.TestCase):
    def comment(self, op, disposition="not-launched", actor=OWNER, cid=7, issue=12,
                reason="verified", body=None):
        return {"issue_number": issue, "comment": {
            "id": cid, "user": dict(actor), "created_at": NOW,
            "body": body or (f"/upstreaming resolve-operation operation={op['operation_id']} "
                             f'disposition={disposition} reason="{reason}"')}}

    def run_resolve(self, rec, op, **kw):
        result = tick(rec, {op["operation_id"]: op}, comments=[self.comment(op, **kw)])
        return result, staged(result, "commands")[0]

    def test_the_controller_records_the_command_as_resolution_evidence(self):
        rec = contribution(activity="waiting_ci")
        op = recovery.charge_launch(operation("planned"), NOW)
        rec["active_operation_id"] = op["operation_id"]
        result, receipt = self.run_resolve(rec, op, reason="no run started")
        self.assertEqual(receipt["result"], "accepted", receipt)
        [evidence] = staged(result, "evidence")
        schemas.validate("evidence", evidence)
        self.assertEqual((evidence["evidence_id"], evidence["kind"], evidence["contribution_id"]),
                         (f"resolution-{op['operation_id']}-7", "resolution", rec["contribution_id"]))
        resolution = evidence["resolution"]
        self.assertEqual({k: resolution[k] for k in ("operation_id", "disposition", "command_id",
                                                     "comment_id", "issue_number",
                                                     "content_digest", "actor", "reason")},
                         {"operation_id": op["operation_id"], "disposition": "not-launched",
                          "command_id": receipt["command_id"], "comment_id": 7,
                          "issue_number": 12, "content_digest": receipt["content_digest"],
                          "actor": OWNER, "reason": "no run started"})
        self.assertEqual(resolution["operation"],
                         {"kind": op["kind"], "status": "planned", "revision": op["revision"],
                          "launch_attempts": 1, "discoveries": 0, "updated_at": op["updated_at"]})
        self.assertEqual((resolution["contribution_state"], resolution["paused"]),
                         ("development.waiting_ci", False))
        self.assertNotIn("no run started", evidence["summary"])
        [closed] = staged(result, "operations")
        self.assertEqual(closed["resolution"]["evidence_id"], evidence["evidence_id"])
        # One state commit: the evidence is staged before the operation.
        kinds = [k for k, _ in result.staged]
        self.assertLess(kinds.index("evidence"), kinds.index("operations"))

    def test_a_refused_resolution_stages_no_evidence(self):
        rec = contribution(activity="waiting_ci")
        op = operation("uncertain")
        cases = {
            "closed": (dict(op, status="confirmed"), {}, "operation already confirmed"),
            "stranger": (op, {"actor": STRANGER}, "unauthorized actor"),
            "other issue": (op, {"issue": 99},
                            f"post this command on the tracking issue of {rec['contribution_id']}"),
        }
        for name, (target, kw, why) in cases.items():
            with self.subTest(case=name):
                result, receipt = self.run_resolve(rec, target, **kw)
                self.assertEqual((receipt["result"], receipt["reason"]), ("rejected", why))
                self.assertEqual(staged(result, "evidence"), [])
                self.assertEqual(staged(result, "operations"), [])

    def test_the_old_evidence_form_is_rejected_with_the_new_form(self):
        op = operation("uncertain")
        body = (f"/upstreaming resolve-operation operation={op['operation_id']} "
                "disposition=failed evidence=ev-9")
        result, receipt = self.run_resolve(contribution(activity="waiting_ci"), op, body=body)
        self.assertEqual((receipt["result"], receipt["reason"]),
                         ("rejected", commands.MOVED_FIELDS[("resolve-operation", "evidence")]))
        self.assertIn(commands.RESOLVE_FORM, receipt["reason"])
        self.assertEqual(staged(result, "evidence"), [])
        import command_feedback
        reply = command_feedback.render(receipt, {"body": body, "user": OWNER})
        self.assertIn(f"**Your action:** Post it again in this form:\n\n```text\n{commands.RESOLVE_FORM}\n```", reply)

    def test_the_reason_is_bounded_data_and_never_rendered(self):
        import state
        import status_ledger
        op = operation("planned")
        rec = contribution(activity="waiting_ci", active_operation_id=op["operation_id"])
        reason = "**bold** @someone [x](https://example.com) a \u2014 b"
        result, receipt = self.run_resolve(rec, op, reason=reason, disposition="failed")
        self.assertEqual(receipt["result"], "accepted", receipt)
        [evidence] = staged(result, "evidence")
        stored = state.normalize_state_text(evidence)
        schemas.validate("evidence", stored)
        self.assertEqual(stored["resolution"]["reason"], reason.replace("\u2014", "--"))
        self.assertLessEqual(len(stored["resolution"]["reason"]), 2000)
        self.assertNotIn("\u2014", json.dumps(stored, ensure_ascii=False))
        self.assertNotIn("someone", stored["summary"])
        final = staged(result, "contributions")[-1]
        # Only the evidence and the receipt of the command hold the reason:
        # no other record, and no entry of the status ledger.
        others = json.dumps([r for k, r in result.staged if k not in ("evidence", "commands")])
        for fragment in ("someone", "bold", "example.com) a"):
            self.assertNotIn(fragment, others)
            for event in staged(result, "events"):
                text = status_ledger.render(dict(event, sequence=3), final,
                                            "https://example.com/run")
                self.assertNotIn(fragment, text)


    def test_an_authorized_resolution_closes_the_operation_and_releases_the_record(self):
        rec = contribution(activity="waiting_ci")
        op = operation("uncertain")
        rec["active_operation_id"] = op["operation_id"]
        result, receipt = self.run_resolve(rec, op)
        self.assertEqual(receipt["result"], "accepted", receipt)
        [closed] = staged(result, "operations")
        self.assertEqual((closed["status"], closed["resolution"]["disposition"]),
                         ("not_launched", "not-launched"))
        self.assertIsNone(staged(result, "contributions")[-1]["active_operation_id"])

    def test_an_unauthorized_actor_is_refused_at_intake(self):
        op = operation("uncertain")
        result, receipt = self.run_resolve(contribution(activity="waiting_ci"), op, actor=STRANGER)
        self.assertEqual((receipt["result"], receipt["reason"]), ("rejected", "unauthorized actor"))
        self.assertEqual(staged(result, "operations"), [])

    def test_a_resolved_provisioning_operation_fires_no_row(self):
        # An operation of the removed provisioning workflow whose effect is
        # unknown is closed by a human; no row is bound to a resolution, so
        # the request stays where the controller provisions its fork itself.
        self.assertEqual(controller.RESOLUTION_FIRES, {})
        self.assertNotIn("fork_provision", {kind for _state, kind in recovery.FIRES})
        for disposition, status in (("failed", "failed"), ("confirmed", "confirmed"),
                                    ("not-launched", "not_launched")):
            with self.subTest(disposition=disposition):
                op = operation("uncertain", kind="fork_provision")
                rec = provisioning_record(active_operation_id=op["operation_id"])
                result, receipt = self.run_resolve(rec, op, disposition=disposition)
                self.assertEqual(receipt["result"], "accepted", receipt)
                self.assertEqual(staged(result, "events"), [])
                self.assertEqual(staged(result, "operations")[0]["status"], status)
                released = staged(result, "contributions")[-1]
                self.assertEqual((engine.state_key(released), released["active_operation_id"],
                                  released["fork"]), ("queued.provisioning", None, None))

    def test_a_resolved_development_pr_operation_only_closes_and_releases(self):
        for disposition, status in (("confirmed", "confirmed"), ("failed", "failed")):
            with self.subTest(disposition=disposition):
                op = operation("planned", kind="dev_pr_create")
                rec = contribution(activity="waiting_ci", active_operation_id=op["operation_id"])
                result, receipt = self.run_resolve(rec, op, disposition=disposition)
                self.assertEqual(receipt["result"], "accepted", receipt)
                # No row is fired by the resolution (a create confirmed at
                # the recorded head makes the CI bootstrap due in the tick).
                self.assertNotIn("confirm_development_pr",
                                 [e["kind"] for e in staged(result, "events")])
                self.assertEqual(staged(result, "operations")[0]["status"], status)
                released = staged(result, "contributions")[0]
                self.assertEqual((engine.state_key(released), released["active_operation_id"],
                                  released["fork"]["pr_number"]),
                                 ("development.waiting_ci", None, rec["fork"]["pr_number"]))



class TestResolveIntakeReplies(unittest.TestCase):
    def test_an_orphaned_operation_is_named_as_such(self):
        op = operation("uncertain", cid="gone--proj/1")
        result = tick(contribution(activity="waiting_ci"), {op["operation_id"]: op},
                      comments=[{"issue_number": 12, "comment": {
                          "id": 70, "user": dict(OWNER), "created_at": NOW,
                          "body": (f"/upstreaming resolve-operation operation={op['operation_id']} "
                                   'disposition=failed reason="x"')}}])
        [receipt] = staged(result, "commands")
        self.assertEqual((receipt["result"], receipt["reason"]),
                         ("rejected", f"operation {op['operation_id']} belongs to no tracked "
                                      "contribution"))

    def test_the_resolution_is_offered_only_in_a_wait_or_a_pause(self):
        op = operation("planned")
        ops = {op["operation_id"]: op}
        out = apply_command(contribution(activity="waiting_ci"),
                            commands.parse('/upstreaming refresh revision=0 reason="x"'),
                            operations=ops, policy_=POLICY)
        self.assertFalse(out.accepted)
        self.assertIn(op["operation_id"], out.reason)
        self.assertNotIn("resolve-operation", out.reason)
        paused = contribution(activity="fix_needed", paused=True, paused_at=NOW,
                              paused_by="human", paused_reason="x")
        out = apply_command(paused, commands.parse('/upstreaming park reason="x"'),
                            operations=ops, policy_=POLICY)
        self.assertFalse(out.accepted)
        self.assertIn(controller.resolve_line(op["operation_id"]), out.reason)


class TestResolutionStateValidation(unittest.TestCase):
    """`state validate` checks that a resolved operation names the resolution
    evidence of that operation."""

    def validate(self, operations, evidence):
        import contextlib
        import io

        import state
        with tempfile.TemporaryDirectory() as directory:
            store = state.StateStore(Path(directory), POLICY)
            for op in operations:
                store.stage("operations", op)
            for record in evidence:
                store.stage("evidence", record)
            store.write_staged()
            err = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                code = state.main(["validate", directory])
            return code, err.getvalue()

    def test_a_resolved_operation_names_its_resolution_evidence(self):
        op = operation("uncertain")
        other = operation("uncertain", kind="ci_rerun")
        evidence = resolution_record(op)
        resolved = recovery.resolve(op, resolve_command(op), actor=OWNER, command_id="comment-9",
                                    evidence=evidence, now=NOW)
        self.assertEqual(self.validate([resolved], [evidence]), (0, ""))
        code, err = self.validate([resolved], [])
        self.assertEqual(code, 1)
        self.assertIn("does not exist", err)
        stray = dict(resolution_record(other), evidence_id=evidence["evidence_id"])
        code, err = self.validate([resolved], [stray])
        self.assertEqual(code, 1)
        self.assertIn("names another operation", err)
        self.assertEqual(self.validate([op, other], []), (0, ""))


if __name__ == "__main__":
    unittest.main()


# --------------------------------------------------------------------------
# Decided readings of the operation rows


class TestDecidedOperationRows(unittest.TestCase):
    def test_a_receipt_takes_the_three_rows_together(self):
        """A planned operation stays `planned` across its launches; its
        verified receipt takes `begin_effect`, `record_response`, and
        `confirm_by_discovery` together. The receipt and a push establish
        exactly the facts of `begin_effect`."""
        op = operation("planned", kind="fork_provision")
        for n in (1, 2):
            op = recovery.charge_launch(op, NOW)
            self.assertEqual((op["status"], recovery.launch_attempts(op)), ("planned", n))
        folded = recovery.fold_receipt(op, external_ids={"provision_run_id": "77"},
                                       detail="read back", now=NOW)
        self.assertEqual(folded["status"], "confirmed")
        self.assertEqual([d["result"] for d in folded["discovery"]], ["confirmed"])
        self.assertEqual(recovery.launch_attempts(folded), 2)
        self.assertIsNone(recovery.transition_problem(op, folded))
        begin = lc.find_edge("planned", "begin_effect", lc.OPERATIONS)
        names = {recovery.PREDICATES[guard].name for guard in begin.transition.guard}
        self.assertEqual(recovery.RECEIPT_FACTS, names)

    def closes(self):
        """Every write that closes an operation, with the records before and
        the tick result: each stages the closed operation and the record
        with the reference released."""
        op = operation("planned", kind="fork_provision")
        rec = contribution(phase="queued", activity="idle", fork=None,
                           active_operation_id=op["operation_id"])
        yield "an open operation of the removed provisioning workflow", op, tick(
            rec, {op["operation_id"]: op})
        for disposition in ("confirmed", "failed", "not-launched"):
            rec = contribution(activity="waiting_ci")
            op = operation("uncertain")
            rec["active_operation_id"] = op["operation_id"]
            yield f"resolve-operation {disposition}", op, tick(
                rec, {op["operation_id"]: op},
                comments=[human(f"/upstreaming resolve-operation operation={op['operation_id']} "
                                f'disposition={disposition} reason="checked"', cid=70)])
        from tests import test_dev_pr
        rec, ops = test_dev_pr.published()
        _res, rec, ops, _events = test_dev_pr.run(rec, ops)
        op = ops[rec["active_operation_id"]]
        # A pause holds a launched operation for its run first.
        res, *_rest = test_dev_pr.run(
            dict(rec, paused=True), ops, 1 + controller.DEV_PR_RUN_SECONDS // 60)
        yield "a stale development PR operation", op, res
        rec, ops = test_dev_pr.published()
        _res, rec, ops, _events = test_dev_pr.run(rec, ops)
        op = ops[rec["active_operation_id"]]
        spent = dict(op, external_ids={recovery.LAUNCH_COUNTER: 3})
        ops[op["operation_id"]] = spent
        res, *_rest = test_dev_pr.run(rec, ops, 6)
        yield "exhaust_development_pr_launches", op, res
        rerun = operation("planned", kind="ci_rerun", cid=rec["contribution_id"])
        rec = dict(rec, activity="waiting_ci", fork=dict(rec["fork"], pr_number=4),
                   active_operation_id=rerun["operation_id"])
        res, *_rest = test_dev_pr.run(rec, {rerun["operation_id"]: rerun}, 6)
        yield "a spent ci_rerun", rerun, res

    def test_the_reference_is_released_in_the_write_that_closes(self):
        for name, op, result in self.closes():
            with self.subTest(close=name):
                [closed] = [o for o in staged(result, "operations")
                            if o["operation_id"] == op["operation_id"]]
                self.assertIn(closed["status"], ("confirmed", "failed", "not_launched"))
                self.assertIsNone(staged(result, "contributions")[-1]["active_operation_id"])
        # No row clears the reference by an effect, other than the merge and the withdrawal of a deleted tracking issue.
        naming = {e.verb for e in lc.table_edges()
                  if "active_operation_id" in {f.split("=", 1)[0] for f in
                                               e.transition.effects.sets
                                               + e.transition.effects.clears}}
        self.assertEqual(naming, {"record_merge", "withdraw_deleted_issue"})

    def test_exhaustion_waits_for_the_end_of_a_pause(self):
        limit = lc.budget_limit("fork_provisioning", POLICY)
        spent = provisioning_record()
        spent["budget"] = dict(spent["budget"], fork_provisioning=limit)
        held = paused(spent)
        # Not while paused, by the row's guard, whatever the failure.
        result = fold(held, outcome(held, "temporary", "read"))
        self.assertEqual(result.staged, [])
        self.assertIn("paused", refusal(held, "require_provisioning_intervention",
                                        policy=POLICY, now=NOW,
                                        facts={"provisioning_failed_temporarily"}))
        # Within the budget the same fact does not take the row.
        self.assertIsNotNone(refusal(provisioning_record(), "require_provisioning_intervention",
                                     policy=POLICY, now=NOW,
                                     facts={"provisioning_failed_temporarily"}))
        # The first failed pass after the pause ends takes the row.
        out = apply_command(held, commands.parse(
            f'/upstreaming resume revision={held["revision"]} reason="x"'), policy_=POLICY)
        self.assertEqual((out.accepted, out.verb), (True, "resume_pause"))
        result = fold(out.record, outcome(out.record, "temporary", "read"))
        [event] = staged(result, "events")
        self.assertEqual(event["kind"], "require_provisioning_intervention")
        wait = staged(result, "contributions")[-1]
        self.assertEqual((wait["pending_human_action"]["kind"],
                          wait["pending_human_action"]["counter"]),
                         (lc.PROVISIONING_EXHAUSTED, "fork_provisioning"))

    def test_every_pending_action_of_the_provisioning_wait_is_resumable(self):
        written = {kind for kind, _counter in controller.PROVISIONING_WAITS}
        self.assertEqual(written, (lc.pending_kinds("queued.waiting_human") - {""})
                         | {lc.PROVISIONING_EXHAUSTED, lc.PROVISIONING_FAILED})
        for kind, counter in sorted(controller.PROVISIONING_WAITS, key=str):
            rec = waiting(kind, counter)
            with self.subTest(kind=kind, counter=counter):
                schemas.validate("contribution", rec)
                out = apply_command(rec, commands.parse(
                    f'/upstreaming resume revision={rec["revision"]} reason="fixed"'),
                    policy_=POLICY)
                self.assertEqual((out.accepted, out.verb), (True, "resume_provisioning"),
                                 out.reason)
                self.assertEqual(engine.state_key(out.record), "queued.idle")
        rec = waiting("something_else", None)
        out = apply_command(rec, commands.parse(
            f'/upstreaming resume revision={rec["revision"]} reason="fixed"'), policy_=POLICY)
        self.assertFalse(out.accepted)
        self.assertIn("not established: the prerequisite is corrected", out.reason)
        self.assertTrue(apply_command(rec, commands.parse('/upstreaming park reason="x"'),
                                      policy_=POLICY).accepted)
