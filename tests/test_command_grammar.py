# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The command grammar is the lifecycle table's: its commands, the intake
commands, and nothing else. Retired commands name their replacement; each
table command applies exactly in the states whose rows take it."""

import copy
import unittest

from pipeline import commands, engine
from pipeline import lifecycle as lc
from pipeline.steps import decide as controller
from tests.helpers import NOW, SHA_A, SHA_B, apply_command, contribution

UPSTREAM_PR = {"id": 9, "number": 9, "url": "https://github.com/example/proj/pull/9",
               "head_repository_id": 2, "head_ref": "riscv64", "head_sha": SHA_A,
               "base_ref": "main", "registered_by": {"id": 1001, "login": "owner"}}


def record_in(state: str, revision: int = 3) -> dict:
    """A record in ``state`` as the table enters it, quiescent."""
    phase, activity = state.split(".")
    rec = contribution(phase=phase, activity=activity, revision=revision,
                       plan_evidence_id="plan-1", scope_paths=["a"],
                       scope_coverage_complete=True)
    if phase in ("queued", "planning", "provisioning"):
        rec["fork"] = None
    if phase in ("upstream_review", "upstream_tracking", "release_wait", "released"):
        rec["upstream_pr"] = copy.deepcopy(UPSTREAM_PR)
    if phase == "parked":
        rec.update(parked_reason="x", previous_phase="development")
    if phase == "closed":
        rec["terminal_reason"] = "abandoned"
    kinds = sorted(lc.pending_kinds(state)) if state in lc.LIFECYCLE else []
    if kinds:
        rec["pending_human_action"] = {"kind": kinds[0], "requested_at": NOW, "reminded_at": None,
                                       "escalated_at": None, "counter": None}
    if state == "handoff.awaiting_submission":
        rec["handoff_request"] = {"command_id": "x", "head": SHA_A, "revision": revision}
        rec["last_ci_evidence_id"] = "ci-x"
    if state == "handoff.waiting_upstream_pr":
        rec["clean_head_sha"] = SHA_A
    return rec


def admitted_states():
    for state in sorted(set(lc.LIFECYCLE)):
        rec = record_in(state)
        if engine.state_problem(rec) is None:
            yield state, rec


class TestGrammarIsTheTable(unittest.TestCase):
    def test_grammar_is_the_table_commands_and_the_intake_commands(self):
        table = {text.split()[-1] for text in (
            *(e.transition.command for e in lc.table_edges()),
            *(t.command for flag in lc.FLAGS.values()
              for t in (*flag.set_by.values(), *flag.cleared_by.values()))) if text}
        self.assertEqual(table, set(engine.TABLE_COMMANDS))
        self.assertEqual(commands.INTAKE_COMMANDS, {"authorize-followup"})
        self.assertNotIn("resolve-operation", commands.GRAMMAR)
        with self.assertRaises(commands.CommandError):
            commands.parse('/upstreaming resolve-operation operation=op-' + "a" * 24
                           + ' disposition=failed reason="r"')
        self.assertEqual(set(commands.GRAMMAR), table | commands.INTAKE_COMMANDS)
        self.assertFalse(hasattr(commands, "DEPRECATED"))
        self.assertFalse(set(commands.RETIRED) & set(commands.GRAMMAR))

    def test_every_retired_command_is_rejected_with_its_replacement(self):
        replacements = {
            "request-handoff": "/upstreaming submit-upstream", "approve-handoff":
            "/upstreaming submit-upstream", "register-upstream-pr": "/upstreaming submit-upstream",
            "block": "/upstreaming pause", "approve-scope": "/upstreaming refresh",
            "provision": "/upstreaming resume", "restart": "/upstreaming refresh",
            "clarify": "/upstreaming resume", "revise-scope": "/upstreaming refresh",
            "force-develop": "/upstreaming refresh revision=N class="}
        self.assertEqual(set(replacements), set(commands.RETIRED))
        for verb, replacement in replacements.items():
            with self.subTest(verb=verb), self.assertRaises(commands.CommandError) as raised:
                commands.parse(f"/upstreaming {verb} revision=1 reason=x")
            self.assertTrue(str(raised.exception).startswith(f"`{verb}` is retired."))
            self.assertIn(replacement, str(raised.exception))

    def test_force_develop_names_the_refresh_with_an_override_from_parked(self):
        self.assertIn("/upstreaming refresh revision=N class=", commands.RETIRED["force-develop"])
        self.assertIn("`parked.idle`", commands.RETIRED["force-develop"])

    def test_every_retired_message_that_names_parked_names_refresh(self):
        for verb, text in commands.RETIRED.items():
            if "`parked.idle`" in text:
                with self.subTest(verb=verb):
                    self.assertIn("/upstreaming refresh revision=N", text)
                    self.assertNotIn("/upstreaming resume", text)

    def test_class_moved_from_resume_to_refresh(self):
        text = '/upstreaming resume revision=1 class=optimized_backend paths="a/b" reason=x'
        with self.assertRaises(commands.CommandError) as raised:
            commands.parse(text)
        self.assertIn(commands.OVERRIDE_FORM, str(raised.exception))
        self.assertEqual(str(raised.exception), commands.MOVED_FIELDS[("resume", "class")])

    def test_a_resume_may_name_a_scope_grant(self):
        cmd = commands.parse('/upstreaming resume revision=8 paths=pyproject.toml,'
                             '.github/workflows/CI.yml operations=rewrite reason="x"')
        self.assertEqual(cmd.args["paths"], "pyproject.toml,.github/workflows/CI.yml")
        self.assertEqual(cmd.args["operations"], "rewrite")
        self.assertEqual(commands.parse("/upstreaming resume revision=8 operations=append,rewrite")
                         .args["operations"], "append,rewrite")
        for bad in ("operations=force", "operations=rewrite,", "operations=", 'paths="a b"'):
            with self.subTest(bad=bad), self.assertRaises(commands.CommandError):
                commands.parse(f"/upstreaming resume revision=8 {bad}")
        self.assertEqual(commands.parse(commands.GRANT_FORM.replace("N", "3")).verb, "resume")

    def test_a_reason_is_bounded_by_its_stored_length(self):
        """Each U+2014 is stored as two hyphens, so the bound is on the
        stored reason: a receipt that keeps it always fits the schemas."""
        import json
        from pathlib import Path

        from pipeline import schemas, state
        dash = "\u2014"
        for verb, extra in (("park", "revision=1 "),
                            ("refresh", "revision=1 ")):
            fits = dash * 1000
            cmd = commands.parse(f'/upstreaming {verb} {extra}reason="{fits}"')
            self.assertEqual(len(state.normalize_state_text(cmd.args["reason"])), 2000)
            for reason in (dash * 1001, dash * 1990, "x" * 1999 + dash):
                with self.subTest(verb=verb, length=len(reason)), \
                        self.assertRaises(commands.CommandError) as raised:
                    commands.parse(f'/upstreaming {verb} {extra}reason="{reason}"')
                self.assertIn("longer than 2000 characters", str(raised.exception))
        schema = json.loads((Path(schemas.__file__).parents[1] / "schemas" /
                             "command.schema.json").read_text(encoding="utf-8"))
        self.assertEqual(commands.REASON_LIMIT,
                         schema["properties"]["args"]["additionalProperties"]["maxLength"])

    def test_optional_fields(self):
        refresh = commands.parse('/upstreaming refresh revision=2 class=optimized_backend '
                                 'paths="a/*,b" reason=r')
        self.assertEqual(refresh.args, {"revision": "2", "class": "optimized_backend",
                                        "paths": "a/*,b", "reason": "r"})
        self.assertEqual(commands.parse(f"/upstreaming refresh revision=2 head={SHA_A} reason=r")
                         .args["head"], SHA_A)
        for text in ("/upstreaming refresh revision=2 class=other reason=r",
                     "/upstreaming resume revision=2 class=optimized_backend reason=r",
                     "/upstreaming retract-pr revision=2",
                     f"/upstreaming retract-pr head={SHA_A}",
                     f"/upstreaming retract-pr revision=2 head={SHA_A} reason=r"):
            with self.subTest(text=text), self.assertRaises(commands.CommandError):
                commands.parse(text)

    def test_the_reason_is_optional_on_every_command(self):
        for text in ("/upstreaming pause", "/upstreaming park", "/upstreaming abandon",
                     "/upstreaming resume revision=2", "/upstreaming refresh revision=2",
                     "/upstreaming refresh revision=2 class=optimized_backend paths=a"):
            with self.subTest(text=text):
                self.assertNotIn("reason", commands.parse(text).args)
        with self.assertRaises(commands.CommandError):
            commands.parse('/upstreaming park reason=""')


class TestCommandsApplyWhereTheTableSays(unittest.TestCase):
    def take(self, rec, text, **kwargs):
        out = apply_command(rec, commands.parse(text), **kwargs)
        if not out.accepted:
            self.assertEqual(out.record, rec)
            self.assertIsNone(out.event)
        return out

    def test_abandon_where_park_applies_and_from_parked(self):
        # One command ends a contribution that is no longer needed: `abandon`
        # applies wherever `park` does, and in `parked.idle`.
        rows = set(engine.command_states("abandon"))
        self.assertEqual(rows, set(engine.command_states("park")) | {"parked.idle"})
        self.assertNotIn("handoff.waiting_upstream_pr", rows)
        self.assertFalse({s for s in rows if s.startswith("release_wait.")})
        for state, rec in admitted_states():
            with self.subTest(state=state):
                out = self.take(rec, '/upstreaming abandon revision=2 reason="not needed"')
                self.assertEqual(out.accepted, state in rows, out.reason)
                if out.accepted:
                    self.assertEqual(engine.state_key(out.record), "closed.idle")
                    self.assertEqual(out.record["terminal_reason"], "abandoned")
                    self.assertEqual(out.record["revision"], rec["revision"])
                    self.assertIsNone(out.record.get("active_task"))
                elif state not in ("closed.idle", "released.idle"):
                    self.assertIn("it applies in `development.agent_running`", out.reason)

    def test_refresh_only_from_the_states_of_its_rows(self):
        rows = set(engine.command_states("refresh"))
        self.assertEqual(rows, {"development.fix_needed", "development.waiting_ci",
                                "development.waiting_human", "handoff.awaiting_submission",
                                "handoff.waiting_human", "handoff.waiting_upstream_pr",
                                "parked.idle"})
        for state, rec in admitted_states():
            head = f" head={SHA_A}" if state == "handoff.waiting_upstream_pr" else ""
            with self.subTest(state=state):
                # The observation of the tick read no pull request open from
                # `riscv64`, which the refresh of `handoff.waiting_human` needs.
                out = self.take(rec, f"/upstreaming refresh revision=3{head} reason=r",
                                branch_pulls=[])
                self.assertEqual(out.accepted, state in rows, out.reason)
                if out.accepted:
                    self.assertEqual(engine.state_key(out.record), "queued.idle")
                    self.assertEqual(out.event["kind"], "restart_generation"
                                     if state == "parked.idle" else "refresh_planning")

    def test_refresh_names_the_exact_clean_head_where_the_table_requires_it(self):
        rec = record_in("handoff.waiting_upstream_pr")
        for text, reason in (
                ("/upstreaming refresh revision=3 reason=r", "head is not the clean head"),
                (f"/upstreaming refresh revision=3 head={SHA_B} reason=r",
                 "head is not the clean head"),
                (f"/upstreaming refresh revision=2 head={SHA_A} reason=r",
                 "stale revision 2, current is 3")):
            with self.subTest(text=text):
                out = self.take(rec, text)
                self.assertEqual((out.accepted, out.reason), (False, reason))
        rec = record_in("development.waiting_ci")
        out = self.take(rec, f"/upstreaming refresh revision=3 head={SHA_A} reason=r")
        self.assertEqual((out.accepted, out.reason),
                         (False, "`head` does not apply to `/upstreaming refresh` in "
                                 "`development.waiting_ci`"))

    def test_retract_pr_is_taken_by_the_table(self):
        rec = record_in("handoff.waiting_upstream_pr")
        out = self.take(rec, f"/upstreaming retract-pr revision=3 head={SHA_A}")
        self.assertEqual((out.accepted, out.reason, out.verb),
                         (True, None, "retract_submission"))
        self.assertEqual(engine.state_key(out.record), "development.fix_needed")
        self.assertEqual(out.record["revision"], 4)
        for name in ("pending_human_action", "handoff_request", "handoff_approval"):
            self.assertIsNone(out.record[name], name)
        for text, reason in (
                (f"/upstreaming retract-pr revision=3 head={SHA_B}", "head is not the clean head"),
                (f"/upstreaming retract-pr revision=2 head={SHA_A}",
                 "stale revision 2, current is 3")):
            with self.subTest(text=text):
                out = self.take(rec, text)
                self.assertEqual((out.accepted, out.reason), (False, reason))
        for state, other in admitted_states():
            if state == "handoff.waiting_upstream_pr":
                continue
            with self.subTest(state=state):
                out = self.take(other, f"/upstreaming retract-pr revision=3 head={SHA_A}")
                self.assertFalse(out.accepted)
                self.assertIn("it applies in `handoff.waiting_upstream_pr`", out.reason)

    def test_refresh_takes_restart_generation_only_from_parked(self):
        for state, rec in admitted_states():
            with self.subTest(state=state):
                head = f" head={SHA_A}" if state == "handoff.waiting_upstream_pr" else ""
                out = self.take(rec, f"/upstreaming refresh revision=3{head} reason=r")
                self.assertEqual(out.accepted and out.event["kind"] == "restart_generation",
                                 state == "parked.idle")

    def test_resume_never_takes_restart_generation(self):
        for state, rec in admitted_states():
            with self.subTest(state=state):
                out = self.take(rec, "/upstreaming resume revision=3 reason=r")
                self.assertFalse(out.accepted and out.event["kind"] == "restart_generation")
                if state == "parked.idle":
                    self.assertFalse(out.accepted)

    def test_force_develop_is_retired(self):
        with self.assertRaises(commands.CommandError) as raised:
            commands.parse('/upstreaming force-develop revision=3 class=configuration_integration '
                           'paths=".github/workflows/*" reason=r')
        self.assertTrue(str(raised.exception).startswith("`force-develop` is retired."))
        self.assertNotIn("force-develop", controller.FOLLOWUP_COMMANDS)


if __name__ == "__main__":
    unittest.main()
