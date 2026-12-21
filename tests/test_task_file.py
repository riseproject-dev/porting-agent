# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""The task of a planner or worker run, resolved from the task file its
dispatch inputs name."""

from __future__ import annotations

import contextlib
import copy
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pipeline import task_build, tasks
from scripts import task_file
from tests import live_widget as live
from tests.helpers import policy

POLICY = policy()
COMMIT = "c" * 40


class Fixture:
    """The live widget task with its task file committed, and the dispatch
    inputs of its run."""

    def __init__(self):
        self.record, self.evidence = live.fresh()
        self.request = tasks.request_from_active(self.record)
        digest = task_build.file_digest_reader(None, self.evidence)
        self.task = task_build.build(self.record, self.evidence, policy=POLICY,
                                    now="2026-11-24T17:00:00+00:00", file_digest=digest)
        self.raw = task_build.file_bytes(self.task)
        self.path = task_build.path(self.task["evidence_id"])
        self.files = {(task_file.CONTROL_REPO, COMMIT, self.path): self.raw}
        launch = tasks.launch(self.request)
        self.inputs = {"contribution_id": launch["contribution_id"],
                       "task_id": launch["task_id"], "revision": str(launch["revision"]),
                       "task_file": launch["task_file"], "ref": COMMIT}

    def fetch(self, repository, ref, path):
        try:
            return self.files[(repository, ref, path)]
        except KeyError:
            raise task_file.Unavailable("no such file") from None

    def resolve(self, inputs=None):
        return task_file.resolve(self.inputs if inputs is None else inputs, self.fetch)


class TestResolve(unittest.TestCase):
    def setUp(self):
        self.f = Fixture()

    def test_the_resolved_task_is_the_task_file_with_its_reference(self):
        resolved = self.f.resolve()
        reference = resolved.pop("task_file")
        self.assertEqual(reference["evidence_id"], self.f.task["evidence_id"])
        self.assertEqual(reference["ref"], COMMIT)
        self.assertEqual(reference["path"], self.f.path)
        self.assertEqual(resolved["dedupe_key"], live.WORK)
        self.assertEqual(resolved["instructions"], self.f.task["data"]["instructions"])

    def test_the_references_name_the_commit_the_run_runs(self):
        resolved = self.f.resolve()
        history = resolved["context"]["history"]
        self.assertEqual((history["repository"], history["ref"], history["evidence_id"]),
                         (task_file.CONTROL_REPO, COMMIT, live.HISTORY))
        [plan] = [i for i in resolved["context"]["reason_evidence"] if i["kind"] == "plan"]
        self.assertEqual(plan["reference"]["ref"], COMMIT)
        self.assertTrue(plan["reference"]["url"].endswith(plan["reference"]["path"]))

    def test_the_resolved_task_names_its_identity(self):
        self.assertEqual(tasks.task_identity(self.f.resolve()), (1, live.WORK))

    def refused(self, inputs, message=None, fixture=None):
        with self.assertRaises(task_file.Refused) as raised:
            (fixture or self.f).resolve(inputs)
        if message:
            self.assertIn(message, str(raised.exception))

    def test_inputs_that_do_not_name_this_task_are_refused(self):
        for change, message in (
                ({"contribution_id": "evil"}, "bad contribution id"),
                ({"task_id": "other--x/1@g1.r1:planning"}, "bad task id"),
                ({"revision": "-1"}, "bad revision"),
                ({"revision": "x"}, "bad revision"),
                ({"task_file": "task-xyz"}, "bad task file evidence id"),
                ({"task_file": "task-" + "0" * 32}, "not derived from the task id"),
                ({"ref": "main"}, "bad control commit")):
            with self.subTest(change=change):
                self.refused(dict(self.f.inputs, **change), message)
        self.refused([], "not an object")

    def test_a_file_of_another_kind_or_identity_is_refused(self):
        for change, message in (
                (lambda d: d.update(kind="work_history"), "identity mismatch"),
                (lambda d: d.update(evidence_id="task-" + "1" * 32), "identity mismatch"),
                (lambda d: d["data"].update(dedupe_key="x@g1.r10:development_repair"),
                 "differ in dedupe_key"),
                (lambda d: d["data"].update(revision=3), "differ in revision"),
                (lambda d: d["data"].update(contribution_id="a/1"), "differ in contribution_id"),
                (lambda d: d.update(data=[]), "holds no task"),
                (lambda d: d["data"].update(task_file={}), "fields of a resolved task")):
            with self.subTest(message=message):
                f = Fixture()
                document = json.loads(f.raw)
                change(document)
                f.files[(task_file.CONTROL_REPO, COMMIT, f.path)] = json.dumps(document).encode()
                self.refused(None, message, f)

    def test_a_reference_that_names_a_commit_or_a_url_itself_is_refused(self):
        for key, value in (("ref", COMMIT), ("url", "https://evil"), ("repository", "evil/x")):
            with self.subTest(key=key):
                f = Fixture()
                document = json.loads(f.raw)
                document["data"]["context"]["history"][key] = value
                f.files[(task_file.CONTROL_REPO, COMMIT, f.path)] = json.dumps(document).encode()
                self.refused(None, "malformed", f)

    def test_the_resolved_task_is_validated_by_a_caller_that_has_the_schemas(self):
        from pipeline import schemas
        resolved = task_file.resolve(self.f.inputs, self.f.fetch,
                                     validate=lambda t: schemas.validate("task", t))
        self.assertEqual(resolved, self.f.resolve())
        with self.assertRaises(task_file.Refused) as raised:
            task_file.resolve(self.f.inputs, self.f.fetch, validate=lambda t: schemas.validate(
                "task", dict(t, instructions=None)))
        self.assertIn("the resolved task is invalid", str(raised.exception))

    def test_a_file_that_cannot_be_read_is_unavailable(self):
        self.f.files.clear()
        with self.assertRaises(task_file.Unavailable):
            self.f.resolve()


class TestCommandLine(unittest.TestCase):
    def run_main(self, inputs, fixture):
        environ = {"CONTRIBUTION_ID": inputs["contribution_id"], "TASK_ID": inputs["task_id"],
                   "REVISION": inputs["revision"], "TASK_FILE": inputs["task_file"],
                   "GITHUB_SHA": inputs["ref"]}
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "out" / "task.json"
            with mock.patch("scripts.task_file.gh_fetch", side_effect=fixture.fetch), \
                    mock.patch.dict("os.environ", environ), \
                    contextlib.redirect_stdout(io.StringIO()) as printed, \
                    contextlib.redirect_stderr(io.StringIO()) as failed:
                code = task_file.main(["resolve", "--out", str(out)])
            return code, printed.getvalue(), failed.getvalue(), (
                json.loads(out.read_text()) if out.exists() else None)

    def test_the_resolved_task_is_written_and_only_its_id_printed(self):
        fixture = Fixture()
        code, printed, _failed, task = self.run_main(fixture.inputs, fixture)
        self.assertEqual(code, 0)
        self.assertEqual(printed.strip(), f"resolved task {fixture.task['evidence_id']}")
        self.assertEqual(task, fixture.resolve())
        self.assertNotIn("instructions", printed)

    def test_the_exit_status_tells_a_refusal_from_an_unreadable_file(self):
        fixture = Fixture()
        inputs = copy.deepcopy(fixture.inputs)
        inputs["revision"] = "999"
        code, _printed, failed, task = self.run_main(inputs, fixture)
        self.assertEqual((code, task), (1, None))
        self.assertIn("task file refused", failed)
        fixture.files.clear()
        code, _printed, _failed, task = self.run_main(fixture.inputs, fixture)
        self.assertEqual((code, task), (3, None))
    def test_the_file_is_read_with_the_token_of_the_job(self):
        done = subprocess.CompletedProcess([], 0, stdout=b"{}")
        with mock.patch("shutil.which", return_value="/usr/bin/gh"), \
                mock.patch("subprocess.run", return_value=done) as run:
            self.assertEqual(task_file.gh_fetch("o/r", COMMIT, ".state/evidence/x.json"), b"{}")
        self.assertEqual(run.call_args.args[0][:2], ["gh", "api"])
        self.assertIn(f"/repos/o/r/contents/.state/evidence/x.json?ref={COMMIT}",
                      run.call_args.args[0])
        with mock.patch("shutil.which", return_value="/usr/bin/gh"), \
                mock.patch("subprocess.run", side_effect=subprocess.CalledProcessError(1, "gh")):
            with self.assertRaises(task_file.Unavailable):
                task_file.gh_fetch("o/r", COMMIT, "p")

    def test_a_runner_without_gh_reads_the_file_with_the_same_request(self):
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = b"{}"
        with mock.patch("shutil.which", return_value=None), \
                mock.patch.dict("os.environ", {"GH_TOKEN": "t"}), \
                mock.patch("urllib.request.urlopen", return_value=response) as opened:
            self.assertEqual(task_file.gh_fetch("o/r", COMMIT, "p.json"), b"{}")
        request = opened.call_args.args[0]
        self.assertEqual(request.full_url, f"https://api.github.com/repos/o/r/contents/p.json?ref={COMMIT}")
        self.assertEqual(request.get_header("Authorization"), "Bearer t")
        self.assertIn("raw", request.get_header("Accept"))
        with mock.patch("shutil.which", return_value=None), \
                mock.patch("urllib.request.urlopen", side_effect=OSError("down")):
            with self.assertRaises(task_file.Unavailable):
                task_file.gh_fetch("o/r", COMMIT, "p.json")


if __name__ == "__main__":
    unittest.main()
