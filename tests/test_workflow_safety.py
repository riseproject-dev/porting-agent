# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""A workflow of the fork is enabled when every job that writes cannot run on
the events the pipeline causes (`pull_request`, pushes of its own branches):
its `if:` gates it to tags, a release or a manual dispatch, or the whole
workflow cannot be triggered by them. `pull_request_target` and
`workflow_run` are never enabled, and an `environment:` is no gate.

The live case is the `CI.yaml` of `riseproject-upstreaming/resvg-py` at the
development head c002ec3 (``tests/fixtures/workflows/resvg-py-CI.yaml``),
which the earlier rule disabled for its tag-gated release jobs."""

from __future__ import annotations

import base64
import unittest
from pathlib import Path

import yaml

from pipeline import collect, handoff, provisioning

FIXTURE = Path(__file__).parent / "fixtures" / "workflows" / "resvg-py-CI.yaml"
TESTPYPI = "    environment: testpypi\n    permissions:\n      id-token: write\n"
TESTPYPI_WRITES = "    environment: testpypi\n    permissions:\n      id-token: write\n      contents: write\n"


def problem(text: str) -> str | None:
    return provisioning.workflow_problem(yaml.safe_load(text), text)


def resvg(old: str = "", new: str = "") -> str:
    text = FIXTURE.read_text()
    if old:
        assert text.count(old) == 1, old
        text = text.replace(old, new)
    return text


class TestTheLiveWorkflow(unittest.TestCase):
    def test_resvg_py_ci_is_enabled(self):
        self.assertIsNone(problem(resvg()))

    def test_a_variant_that_writes_on_a_pull_request_stays_disabled(self):
        variants = {
            "release ungated": ("    if: ${{ startsWith(github.ref, 'refs/tags/') }}\n    needs:\n"
                                "      - wheel-coverage-linux\n      - wheel-coverage-windows\n"
                                "      - wheel-coverage-windows-arm64\n      - wheel-coverage-macos\n"
                                "      - musllinux\n      - android\n      - sdist\n    environment: pypi",
                                "    needs:\n      - wheel-coverage-linux\n      - wheel-coverage-windows\n"
                                "      - wheel-coverage-windows-arm64\n      - wheel-coverage-macos\n"
                                "      - musllinux\n      - android\n      - sdist\n    environment: pypi"),
            "a tag test that can be negated": (
                "if: ${{ startsWith(github.ref, 'refs/tags/') }}\n    needs",
                "if: ${{ !startsWith(github.ref, 'refs/tags/') }}\n    needs"),
            "workflow-level contents write": ("permissions:\n  contents: read\n",
                                              "permissions:\n  contents: write\n"),
            "write-all": ("permissions:\n  contents: read\n", "permissions: write-all\n"),
        }
        for name, (old, new) in variants.items():
            with self.subTest(name=name):
                self.assertIsNotNone(problem(resvg(old, new)))

    def test_an_oidc_publisher_on_pull_requests_is_enabled(self):
        # `id-token: write` writes nothing the fork organization holds: no
        # relying party trusts an OIDC token of the fork.
        self.assertIsNone(problem(resvg(
            "if: ${{ github.event_name == 'workflow_dispatch' && inputs.testpypi }}",
            "if: ${{ github.event_name == 'workflow_dispatch' || "
            "github.event_name == 'pull_request' }}")))

    def test_an_environment_alone_is_no_gate(self):
        text = resvg("    if: ${{ github.event_name == 'workflow_dispatch' && inputs.testpypi }}\n", "")
        self.assertIn("environment: testpypi", text)
        self.assertIsNone(problem(text))
        text = text.replace(TESTPYPI, TESTPYPI_WRITES)
        self.assertIn("job testpypi writes contents", problem(text))


PR_AND_PUSH = frozenset({"pull_request", "push"})


class TestTheRule(unittest.TestCase):
    def test_privileged_triggers_are_never_enabled(self):
        for on in ("pull_request_target:", "workflow_run:\n    workflows: [CI]"):
            with self.subTest(on=on):
                text = f"on:\n  {on}\npermissions: {{}}\njobs:\n  a: {{runs-on: x, steps: []}}\n"
                self.assertIn("triggered by", problem(text))

    def test_a_workflow_the_pipeline_cannot_trigger_may_write(self):
        for on in ("push:\n    tags: ['v*']", "release:\n    types: [published]",
                   "workflow_dispatch:", "push:\n    branches: [main, 'release/**']"):
            with self.subTest(on=on):
                text = (f"on:\n  {on}\npermissions: {{contents: write, id-token: write}}\n"
                        "jobs:\n  publish: {runs-on: x, steps: []}\n")
                self.assertIsNone(problem(text))
        for on in ("push:", "push:\n    branches: ['**']", "push:\n    branches: ['riscv64*']",
                   "push:\n    branches-ignore: [main]", "pull_request:\n    branches: [main]",
                   "schedule:\n    - cron: '0 0 * * *'", "issue_comment:"):
            with self.subTest(on=on):
                text = (f"on:\n  {on}\npermissions: {{contents: write}}\n"
                        "jobs:\n  publish: {runs-on: x, steps: []}\n")
                self.assertIsNotNone(problem(text))

    def test_an_ungated_oidc_publisher_leaves_the_tests_running(self):
        """The `main.yml` of `G-Research/ahocorasick_rs`: its `publish` job
        has `id-token: write` and runs on every event, and only its PyPI
        step is gated to tags. It was the fork's only CI."""
        text = ("on:\n  push:\n    branches: [main]\n    tags: ['*']\n"
                "  pull_request:\n    branches: [main]\n"
                "jobs:\n  tests: {runs-on: x, steps: []}\n"
                "  publish:\n    needs: [tests]\n    environment: release\n    runs-on: x\n"
                "    permissions: {id-token: write}\n"
                "    steps:\n      - uses: actions/download-artifact@v8\n"
                "      - uses: pypa/gh-action-pypi-publish@v1\n"
                "        if: startsWith(github.ref, 'refs/tags/')\n")
        self.assertIsNone(problem(text))

    def test_a_job_permission_replaces_the_workflow_one(self):
        text = ("on: [pull_request]\npermissions: {contents: write}\n"
                "jobs:\n  test: {runs-on: x, permissions: {contents: read}, steps: []}\n")
        self.assertIsNone(problem(text))
        text = ("on: [pull_request]\npermissions: read-all\n"
                "jobs:\n  test: {runs-on: x, permissions: {checks: write}, steps: []}\n")
        self.assertIn("writes checks", problem(text))

    def test_the_gates(self):
        gated = ("startsWith(github.ref, 'refs/tags/')", "${{ github.ref_type == 'tag' }}",
                 "github.event_name == 'release'", "${{ github.event_name == 'workflow_dispatch' }}",
                 "(github.event_name == 'release') || (github.event_name == 'push' && "
                 "startsWith(github.event.ref, 'refs/tags/v'))", "false", False)
        for condition in gated:
            with self.subTest(condition=condition):
                self.assertTrue(provisioning.job_gated(condition))
        for condition in ("github.event_name == 'push'",
                          "startsWith(github.ref, 'refs/tags/') || github.ref_name == 'riscv64'",
                          "!startsWith(github.ref, 'refs/tags/')", "always()", None, "",
                          "github.event.pull_request.merged == true",
                          "${{ github.event_name == 'release' }} && ${{ x }}"):
            with self.subTest(condition=condition):
                self.assertFalse(provisioning.job_gated(condition))

    def test_a_named_branch_the_pipeline_cannot_push_is_a_gate(self):
        """On a `pull_request` event `github.ref_name` is `<n>/merge` and
        `github.ref` is `refs/pull/<n>/merge`, and the pipeline pushes only
        `riscv64` branches, so a test that the ref is `main` is false on all
        of them."""
        for condition in ("github.ref_name == 'main'", "'main' == github.ref_name",
                          "${{ github.ref == 'refs/heads/master' }}",
                          "github.event.ref == 'refs/heads/main'",
                          "'refs/heads/main' == github.ref", "GitHub.Ref_Name == 'main'",
                          "github.event_name == 'push' && github.ref_name == 'main'",
                          "(github.ref_name == 'main') || startsWith(github.ref, 'refs/tags/')",
                          "github.ref == 'refs/heads/main' || github.ref_name == 'release/1.x'"):
            with self.subTest(condition=condition):
                self.assertTrue(provisioning.job_gated(condition, fires=PR_AND_PUSH))
                self.assertTrue(provisioning.job_gated(condition, fires=frozenset({"pull_request"})))
                # A schedule or a comment runs on the fork's default branch.
                for other in ("schedule", "issue_comment", "issues", "repository_dispatch"):
                    self.assertFalse(provisioning.job_gated(condition, fires=PR_AND_PUSH | {other}))
                self.assertFalse(provisioning.job_gated(condition))
        for condition in ("github.ref_name == 'riscv64'", "github.ref_name == 'riscv64-dev'",
                          "github.ref_name == 'RISCV64-dev'", "github.ref == 'refs/heads/riscv64'",
                          "github.event.ref == 'refs/heads/riscv64-other'",
                          "github.ref_name == 'riscv64-x'", "github.ref_name == 'main*'",
                          "github.ref == 'refs/heads/**'", "github.ref_name == '12/merge'",
                          "github.ref_name == ''", "github.ref == 'refs/heads/'",
                          "github.ref_name != 'main'", "github.ref != 'refs/heads/main'",
                          "!(github.ref_name == 'main')", "github.head_ref == 'main'",
                          "github.base_ref == 'main'", "contains(github.ref, 'main')",
                          "startsWith(github.ref, 'refs/heads/main')",
                          "github.ref_name == 'main' || always()",
                          "github.ref_name == 'main' || github.ref_name == 'riscv64'"):
            with self.subTest(condition=condition):
                self.assertFalse(provisioning.job_gated(condition, fires=PR_AND_PUSH))

    def test_a_release_job_on_the_default_branch_leaves_the_ci_running(self):
        """The `ci.yml` of `Bluetooth-Devices/cached-ipaddress` and
        `convertertools`: its `release` job writes contents on `main` only."""
        text = ("on:\n  push:\n    branches: [main]\n  pull_request:\n"
                "jobs:\n  test: {runs-on: x, steps: []}\n"
                "  release:\n    needs: [test]\n    runs-on: x\n"
                "    if: github.ref_name == 'main'\n"
                "    permissions: {contents: write, id-token: write}\n    steps: []\n")
        self.assertIsNone(problem(text))
        self.assertIn("job release writes contents",
                      problem(text.replace("'main'", "'riscv64-dev'")))
        for other in ("  schedule:\n    - cron: '0 0 * * *'\n", "  issue_comment:\n"):
            with self.subTest(other=other):
                self.assertIn("job release writes contents and is not gated",
                              problem(text.replace("  pull_request:\n", "  pull_request:\n" + other)))
        # A dispatch is a gate, and the pipeline's own dispatch is on `riscv64`.
        dispatched = text.replace("  pull_request:\n", "  pull_request:\n  workflow_dispatch:\n")
        self.assertIsNone(problem(dispatched))
        self.assertIsNone(handoff.dispatch_refusal(dispatched))

    def test_another_repository_owner_is_a_gate(self):
        """Every workflow the pipeline causes runs in a fork of the fork
        organization, so a test of another owner is false on all of them."""
        for condition in ("github.repository_owner == 'ssciwr'", "'ssciwr' == github.repository_owner",
                          "github.repository == 'ssciwr/clang-tidy-wheel'",
                          "'ssciwr/clang-tidy-wheel' == github.repository",
                          "github.event_name == 'push' && github.repository_owner == 'ssciwr'"):
            with self.subTest(condition=condition):
                self.assertTrue(provisioning.job_gated(condition))
        for condition in ("github.repository_owner == 'riseproject-upstreaming'",
                          "github.repository_owner == 'RISEProject-Upstreaming'",
                          "'riseproject-upstreaming/clang-tidy-wheel' == github.repository",
                          "github.repository == 'RiseProject-Upstreaming/clang-tidy-wheel'",
                          "github.repository_owner != 'ssciwr'",
                          "github.repository != 'ssciwr/clang-tidy-wheel'",
                          "github.repository == 'ssciwr'", "github.repository_owner == ''",
                          "!(github.repository_owner == 'ssciwr')",
                          "github.repository_owner == 'ssciwr' || always()"):
            with self.subTest(condition=condition):
                self.assertFalse(provisioning.job_gated(condition))

    def test_an_upstream_only_publisher_leaves_the_ci_running(self):
        """The `release.yml` of `ssciwr/clang-tidy-wheel`: its `upload_pypi`
        job writes contents in the upstream repository only."""
        text = ("on:\n  push:\n    branches: [main]\n  pull_request:\n  workflow_dispatch:\n"
                "jobs:\n  build-wheels: {runs-on: x, steps: []}\n"
                "  upload_pypi:\n    needs: [build-wheels]\n    runs-on: x\n"
                "    if: github.repository_owner == 'ssciwr'\n"
                "    permissions: {id-token: write, contents: write}\n    steps: []\n")
        self.assertIsNone(problem(text))
        self.assertIn("job upload_pypi writes contents",
                      problem(text.replace("'ssciwr'", "'riseproject-upstreaming'")))

    def test_not_a_pull_request_is_a_gate_only_when_nothing_else_fires(self):
        """A tag-pushed publisher whose series adds `pull_request` and keeps
        its release job off it."""
        def publisher(on, condition="github.event_name != 'pull_request'"):
            return (f"on:\n{on}jobs:\n  wheels: {{runs-on: x, steps: []}}\n"
                    f"  release:\n    if: {condition}\n    runs-on: x\n"
                    "    permissions: {contents: write}\n    steps: []\n")
        tags = "  push:\n    tags: ['[0-9]+.[0-9]+.[0-9]+']\n"
        for on in (tags + "  pull_request:\n", "  release:\n  pull_request:\n",
                   "  push:\n    branches: [main]\n  pull_request:\n"):
            with self.subTest(on=on):
                self.assertIsNone(problem(publisher(on)))
        self.assertIsNone(problem(publisher(tags + "  pull_request:\n",
                                            "\"'pull_request' != github.event_name\"")))
        for on in ("  push:\n  pull_request:\n", "  push:\n    branches: ['**']\n  pull_request:\n",
                   tags + "  pull_request:\n  schedule: [{cron: '0 0 * * *'}]\n",
                   tags + "  pull_request:\n  workflow_call:\n",
                   tags + "  pull_request:\n  issue_comment:\n"):
            with self.subTest(on=on):
                self.assertIn("job release writes contents", problem(publisher(on)))
        for condition in ("github.event_name != 'push'",
                          "github.event_name != 'pull_request' || always()"):
            with self.subTest(condition=condition):
                self.assertIsNotNone(problem(publisher(tags + "  pull_request:\n", condition)))
        self.assertFalse(provisioning.job_gated("github.event_name != 'pull_request'"))
        # The handoff's dispatch reaches the job, so it is never dispatched.
        dispatched = publisher(tags + "  pull_request:\n  workflow_dispatch:\n")
        self.assertIsNone(problem(dispatched))
        self.assertIsNotNone(handoff.dispatch_refusal(dispatched))


DISPATCH_GATED = ("on:\n  pull_request:\n  workflow_dispatch:\npermissions: {contents: read}\n"
                  "jobs:\n  test: {runs-on: x, steps: []}\n"
                  "  publish:\n    runs-on: x\n    if: github.event_name == 'workflow_dispatch'\n"
                  "    permissions: {contents: write}\n    steps: []\n")


class TestThePipelinesOwnDispatch(unittest.TestCase):
    """The handoff dispatches the project's CI on the clean head, so a
    writing job gated only to a manual dispatch is enabled but never
    dispatched by the pipeline."""

    def test_a_writer_gated_to_a_dispatch_is_enabled_but_never_dispatched(self):
        self.assertIsNone(problem(DISPATCH_GATED))
        self.assertIn("job publish writes contents and is not gated to tags or a release",
                      handoff.dispatch_refusal(DISPATCH_GATED))

    def test_resvg_py_ci_may_be_dispatched_since_its_input_defaults_to_false(self):
        # `testpypi` runs on `workflow_dispatch && inputs.testpypi`; the
        # dispatch passes no input and the boolean defaults to false.
        self.assertIsNone(handoff.dispatch_refusal(resvg()))
        writes = resvg(TESTPYPI, TESTPYPI_WRITES)
        self.assertIsNone(handoff.dispatch_refusal(writes))
        for old, new in (("        default: false\n", "        default: true\n"),
                         ("inputs.testpypi }}", "inputs.testpypi == true }}")):
            with self.subTest(old=old):
                self.assertIsNone(handoff.dispatch_refusal(resvg(old, new)))
                self.assertIn("job testpypi writes contents", handoff.dispatch_refusal(
                    writes.replace(old, new)))

    def test_the_build_reports_why_and_dispatches_nothing(self):
        class Read:
            def get(self, path):
                if "/contents/" in path:
                    return {"content": base64.b64encode(DISPATCH_GATED.encode()).decode()}
                raise AssertionError(path)
        dispatched = []
        ci = handoff.dispatch_clean_head_ci(
            Read(), fork="riseproject-upstreaming/proj", head="a" * 40,
            workflow_path=".github/workflows/ci.yml",
            dispatch=lambda path, body: dispatched.append(path))
        self.assertEqual(dispatched, [])
        self.assertEqual(ci["ci_dispatch"], handoff.UNSUPPORTED)
        self.assertIn(".github/workflows/ci.yml is not dispatched: job publish writes contents",
                      ci["ci_reason"])


class Fork:
    """A fork with one workflow, disabled by the earlier rule."""

    def __init__(self, text: str, extra: list | None = None):
        self.text, self.state, self.writes = text, "disabled_manually", []
        self.extra = extra or []

    def paginate_all(self, path, *, key=None, **_kwargs):
        return self.get(path)[key]

    def get(self, path):
        if "/contents/.github/workflows?ref=" in path:
            return [{"type": "file", "name": "CI.yaml", "path": ".github/workflows/CI.yaml"},
                    *self.extra]
        if "/contents/.github/workflows/CI.yaml" in path:
            return {"type": "file", "encoding": "base64",
                    "content": base64.b64encode(self.text.encode()).decode()}
        if path.endswith("/actions/workflows?per_page=100"):
            return {"total_count": 1, "workflows": [{"path": ".github/workflows/CI.yaml",
                                                     "state": self.state}]}
        raise AssertionError(path)

    def write(self, method, path, body):
        self.writes.append((method, path))
        self.state = "active" if path.endswith("/enable") else "disabled_manually"
        return {}


class TestTheDevelopmentPrRunEnablesIt(unittest.TestCase):
    def test_the_disabled_live_workflow_is_enabled_again(self):
        fork = Fork(resvg())
        configured = provisioning.configure_inherited_workflows(
            fork, "riseproject-upstreaming/resvg-py", "riscv64-dev")
        self.assertEqual(configured, {"enabled": [".github/workflows/CI.yaml"], "disabled": [],
                                      "unregistered": [], "to_disable": []})
        self.assertEqual(fork.writes, [
            ("PUT", "/repos/riseproject-upstreaming/resvg-py/actions/workflows/CI.yaml/enable")])
        # An unsafe copy is disabled again.
        fork.text = resvg("permissions:\n  contents: read\n", "permissions: write-all\n")
        configured = provisioning.configure_inherited_workflows(
            fork, "riseproject-upstreaming/resvg-py", "riscv64-dev")
        self.assertEqual(configured["disabled"], [".github/workflows/CI.yaml"])
        self.assertEqual(fork.state, "disabled_manually")

    def test_a_subdirectory_or_another_file_is_not_a_workflow(self):
        fork = Fork(resvg(), extra=[
            {"type": "dir", "name": "utils", "path": ".github/workflows/utils"},
            {"type": "file", "name": "README.md", "path": ".github/workflows/README.md"}])
        configured = provisioning.configure_inherited_workflows(
            fork, "riseproject-upstreaming/resvg-py", "riscv64-dev")
        self.assertEqual(configured, {"enabled": [".github/workflows/CI.yaml"], "disabled": [],
                                      "unregistered": [], "to_disable": []})
        # Any other entry is still refused.
        fork = Fork(resvg(), extra=[
            {"type": "symlink", "name": "x.yml", "path": ".github/workflows/x.yml"}])
        with self.assertRaises(provisioning.ProvisionError):
            provisioning.configure_inherited_workflows(
                fork, "riseproject-upstreaming/resvg-py", "riscv64-dev")


UNSAFE_PUBLISH = resvg("permissions:\n  contents: read\n", "permissions:\n  contents: write\n")


class LargeFork(Fork):
    """A fork with more workflows than one page of the Actions inventory
    lists; the last one, on the second page, must be disabled."""

    NAMES = [f"w{n:03}.yml" for n in range(166)]
    LAST = f".github/workflows/{NAMES[-1]}"

    def __init__(self):
        super().__init__(resvg())
        self.pages = 0

    def _request(self, url, *_args):
        self.pages += 1
        first = "&page=2" not in url
        names = self.NAMES[:100] if first else self.NAMES[100:]
        return ({"total_count": len(self.NAMES),
                 "workflows": [{"path": f".github/workflows/{n}", "state": "active"} for n in names]},
                {"Link": f'<{url}&page=2>; rel="next"'} if first else {})

    def paginate_all(self, path, *, key=None, **_kwargs):
        api = collect.Api(token="t")
        api._request = self._request
        return api.paginate_all(path, key=key)

    def get(self, path):
        if "/contents/.github/workflows?ref=" in path:
            return [{"type": "file", "name": n, "path": f".github/workflows/{n}"}
                    for n in self.NAMES]
        text = UNSAFE_PUBLISH if f"/{self.LAST}?" in path else self.text
        return {"type": "file", "encoding": "base64",
                "content": base64.b64encode(text.encode()).decode()}


class TestAForkWithManyWorkflows(unittest.TestCase):
    def test_every_workflow_is_read_whatever_their_number(self):
        fork = LargeFork()
        configured = provisioning.configure_inherited_workflows(
            fork, "riseproject-upstreaming/proj", "main")
        self.assertEqual(configured, {"enabled": [], "disabled": [fork.LAST], "unregistered": [], "to_disable": []})
        # Both pages are read once: a complete inventory needs no re-enable.
        self.assertEqual(fork.pages, 2)
        self.assertEqual(fork.writes, [
            ("PUT", f"/repos/riseproject-upstreaming/proj/actions/workflows/{fork.NAMES[-1]}/disable")])


class PartialFork:
    """A fresh fork with two workflows, of which GitHub has registered only
    the first; ``register`` is how many the Actions re-enable registers, and
    ``unsafe`` makes the second one a workflow that must be disabled."""

    def __init__(self, register: int, unsafe: bool = False):
        self.registered, self.register, self.writes = 1, register, []
        self.unsafe = unsafe

    def paginate_all(self, path, *, key=None, **_kwargs):
        return self.get(path)[key]

    def get(self, path):
        if "/contents/.github/workflows?ref=" in path:
            return [{"type": "file", "name": name, "path": f".github/workflows/{name}"}
                    for name in ("a.yml", "b.yml")]
        if "/contents/.github/workflows/" in path:
            text = UNSAFE_PUBLISH if self.unsafe and path.split("?")[0].endswith("b.yml") \
                else resvg()
            return {"type": "file", "encoding": "base64",
                    "content": base64.b64encode(text.encode()).decode()}
        if path.endswith("/actions/workflows?per_page=100"):
            listed = [{"path": f".github/workflows/{name}", "state": "active"}
                      for name in ("a.yml", "b.yml")[:self.registered]]
            return {"total_count": len(listed), "workflows": listed}
        raise AssertionError(path)

    def write(self, method, path, body):
        self.writes.append((method, path, body))
        if path.endswith("/actions/permissions") and body.get("enabled"):
            self.registered = self.register
        if path.endswith("/enable"):
            raise provisioning.ProvisionError("HTTP 404", failure="write_refused")
        return {}


class TestAPartiallyRegisteredFork(unittest.TestCase):
    def test_a_partial_inventory_does_not_touch_the_actions_switch(self):
        fork = PartialFork(register=2)
        provisioning.configure_inherited_workflows(fork, "riseproject-upstreaming/proj", "main")
        self.assertEqual(fork.writes, [])

    def test_a_safe_workflow_still_unregistered_is_left_to_github(self):
        fork = PartialFork(register=1)
        configured = provisioning.configure_inherited_workflows(
            fork, "riseproject-upstreaming/proj", "main")
        self.assertEqual(configured["unregistered"], [".github/workflows/b.yml"])
        self.assertFalse([w for w in fork.writes if w[1].endswith(("/enable", "/disable"))])
        # The development PR pass reads the same inventory and writes nothing either.
        configured = provisioning.configure_inherited_workflows(
            fork, "riseproject-upstreaming/proj", "riscv64-dev")
        self.assertEqual(configured["unregistered"], [".github/workflows/b.yml"])

    def test_an_unsafe_workflow_still_unregistered_is_left_to_disable(self):
        fork = PartialFork(register=1, unsafe=True)
        configured = provisioning.configure_inherited_workflows(
            fork, "riseproject-upstreaming/proj", "main")
        path = ".github/workflows/b.yml"
        self.assertEqual((configured["unregistered"], configured["to_disable"],
                          configured["disabled"], fork.writes), ([path], [path], [], []))

    def test_it_is_disabled_once_registered(self):
        fork, name = PartialFork(register=1, unsafe=True), "riseproject-upstreaming/proj"
        path = ".github/workflows/b.yml"
        self.assertEqual(provisioning.registered_to_disable(fork, name, [path]), ([], []))
        fork.registered = 2
        self.assertEqual(provisioning.registered_to_disable(fork, name, [path]), ([path], []))
        # One that a later commit made safe is not disabled.
        fork.unsafe = False
        self.assertEqual(provisioning.registered_to_disable(fork, name, [path]), ([], []))
        # A workflow that still reads active is not reported as disabled.
        self.assertEqual(provisioning.disable_workflows(fork, name, [path]), [])
        self.assertEqual([w[1] for w in fork.writes],
                         [f"/repos/{name}/actions/workflows/b.yml/disable"])


class NoWorkflowsFork:
    """A fork whose project has no `.github/workflows` directory."""

    def __init__(self, branch: bool = True):
        self.branch, self.writes = branch, []

    def paginate_all(self, path, *, key=None, **_kwargs):
        return self.get(path)[key]

    def get(self, path):
        if "/contents/.github/workflows?ref=" in path:
            raise collect.CollectError(f"GET https://api.github.com{path}: HTTP 404")
        if "/branches/" in path:
            if not self.branch:
                raise collect.CollectError(f"GET https://api.github.com{path}: HTTP 404")
            return {"name": "main", "commit": {"sha": "a" * 40,
                                               "commit": {"tree": {"sha": "b" * 40}},
                                               "parents": []}}
        if path.endswith("/actions/workflows?per_page=100"):
            return {"total_count": 0, "workflows": []}
        raise AssertionError(path)

    def write(self, method, path, body):
        self.writes.append((method, path, body))
        return {}


class TestAProjectWithoutWorkflows(unittest.TestCase):
    def test_a_readable_branch_without_the_directory_has_nothing_to_configure(self):
        fork = NoWorkflowsFork()
        configured = provisioning.configure_inherited_workflows(
            fork, "riseproject-upstreaming/proj", "main")
        self.assertEqual(configured, {"enabled": [], "disabled": [], "unregistered": [], "to_disable": []})
        self.assertEqual(fork.writes, [])

    def test_a_404_on_an_unreadable_branch_stays_a_failed_read(self):
        with self.assertRaises(collect.CollectError):
            provisioning.configure_inherited_workflows(
                NoWorkflowsFork(branch=False), "riseproject-upstreaming/proj", "main")


if __name__ == "__main__":
    unittest.main()
