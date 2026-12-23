# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Section 21: state publisher final-tree checks, hostile publisher inputs."""

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from pipeline import publisher, state
from pipeline.common import canonical_json
from tests.helpers import commit_files, contribution, git, init_repo, policy


class TestStateDiff(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = init_repo(Path(self.tmp.name) / "control")
        self.base = commit_files(self.repo, {"README.md": "x\n", ".github/workflows/a.yml": "on: push\n"})
        self.p = policy()
        self.rec = contribution()
        self.path = state.record_path("contributions", self.rec)

    def tearDown(self):
        self.tmp.cleanup()

    def check(self, cand):
        return state.validate_state_diff(self.repo, self.base, cand, self.p)

    def observe_migration(self, *, expected_sha: str | None = None):
        dash = chr(0x2014)
        evidence = {
            "schema_version": 1,
            "evidence_id": "legacy-observe-rehearsal",
            "contribution_id": self.rec["contribution_id"],
            "kind": "rehearsal",
            "policy_version": "test",
            "collected_at": self.rec["created_at"],
            "summary": f"prepared{dash}single commit",
        }
        path = state.record_path("evidence", evidence)
        data = canonical_json(evidence).encode()
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        migration = state.LegacyTextMigration(
            path=path,
            sha256=expected_sha or hashlib.sha256(data).hexdigest(),
            contribution_id=self.rec["contribution_id"],
            migration_id="test-observe-u2014-migration",
        )
        return migration, path, data

    def test_valid_state_commit(self):
        c = commit_files(self.repo, {self.path: canonical_json(self.rec)})
        rep = self.check(c)
        self.assertTrue(rep.ok, rep.problems)

    def test_rejects_non_state_and_mixed(self):
        c = commit_files(self.repo, {self.path: canonical_json(self.rec),
                                     ".github/workflows/a.yml": "on: [push, schedule]\n"})
        rep = self.check(c)
        self.assertIn(".github/workflows/a.yml: outside .state/", rep.problems)

    def test_rejects_invalid_schema_and_identity_mismatch(self):
        bad = dict(self.rec, phase="shipping")
        c = commit_files(self.repo, {self.path: canonical_json(bad)})
        self.assertFalse(self.check(c).ok)
        git(self.repo, "reset", "-q", "--hard", self.base)
        c = commit_files(self.repo, {".state/contributions/other.json": canonical_json(self.rec)})
        self.assertTrue(any("identity" in p for p in self.check(c).problems))

    def test_rejects_symlink_mode_and_secret(self):
        link = self.repo / ".state/contributions/link.json"
        link.parent.mkdir(parents=True)
        link.symlink_to("../../README.md")
        git(self.repo, "add", str(link.relative_to(self.repo)))
        git(self.repo, "commit", "-q", "-m", "l")
        self.assertTrue(any("mode 120000" in p for p in self.check(git(self.repo, "rev-parse", "HEAD")).problems))
        git(self.repo, "reset", "-q", "--hard", self.base)
        c = commit_files(self.repo, {self.path: canonical_json(self.rec)}, mode=0o755)
        self.assertTrue(any("mode 100755" in p for p in self.check(c).problems))
        git(self.repo, "reset", "-q", "--hard", self.base)
        leaked = dict(self.rec, blocked_reason="token ghp_" + "A" * 36)
        c = commit_files(self.repo, {self.path: canonical_json(leaked)})
        self.assertTrue(any("credential" in p for p in self.check(c).problems))

    def test_rejects_delete_rename_escape_and_stale_base(self):
        c1 = commit_files(self.repo, {self.path: canonical_json(self.rec)})
        base2 = c1
        (self.repo / "docs").mkdir()
        git(self.repo, "mv", self.path, "docs/escaped.json")
        git(self.repo, "commit", "-q", "-m", "mv")
        rep = state.validate_state_diff(self.repo, base2, git(self.repo, "rev-parse", "HEAD"), self.p)
        self.assertTrue(any("deletion" in p for p in rep.problems))
        self.assertTrue(any("docs/escaped.json: outside" in p for p in rep.problems))
        # Candidate not directly on top of the trusted base (concurrent main commit).
        rep = state.validate_state_diff(self.repo, self.base, git(self.repo, "rev-parse", "HEAD"), self.p)
        self.assertTrue(any("single commit" in p for p in rep.problems))

    def test_committed_events_are_append_only(self):
        event = {
            "schema_version": 1,
            "contribution_id": self.rec["contribution_id"],
            "sequence": 0,
            "at": self.rec["created_at"],
            "kind": "created",
            "from": {},
            "to": {},
            "cause": {"type": "observation", "id": None},
            "revision_bumped": False,
        }
        path = state.record_path("events", event)
        first = commit_files(self.repo, {path: canonical_json(event)})
        changed = dict(event, kind="rewritten")
        second = commit_files(self.repo, {path: canonical_json(changed)})
        report = state.validate_state_diff(self.repo, first, second, self.p)
        self.assertIn(f"{path}: committed events are append-only", report.problems)

    def test_case_collision(self):
        other = dict(self.rec, contribution_id="Example--proj/12")
        c = commit_files(self.repo, {self.path: canonical_json(self.rec),
                                     state.record_path("contributions", other): canonical_json(other)})
        self.assertTrue(any("collides" in p for p in self.check(c).problems))

    def test_store_rejects_symlinked_roots_and_case_collisions(self):
        outside = self.repo.parent / "outside"
        outside.mkdir()
        state_root = self.repo / ".state"
        state_root.mkdir()
        (state_root / "contributions").symlink_to(outside, target_is_directory=True)
        store = state.StateStore(self.repo, self.p)
        with self.assertRaises(state.StateError):
            store.load_all("contributions")
        (state_root / "contributions").unlink()
        directory = state_root / "contributions"
        directory.mkdir()
        first = self.rec
        second = dict(self.rec, contribution_id=self.rec["contribution_id"].upper())
        (directory / "example--proj--12.json").write_text(canonical_json(first))
        (directory / "EXAMPLE--PROJ--12.json").write_text(canonical_json(second))
        with self.assertRaises(state.StateError):
            store.load_all("contributions")

    def test_store_normalizes_all_untrusted_state_text_paths(self):
        dash = chr(0x2014)
        st = state.StateStore(self.repo, self.p)
        evidence_kinds = ("plan", "rehearsal", "ci", "human_relay")
        paths = []
        for index, evidence_kind in enumerate(evidence_kinds):
            evidence = {
                "schema_version": 1,
                "evidence_id": f"evidence-{index}",
                "contribution_id": self.rec["contribution_id"],
                "kind": evidence_kind,
                "policy_version": "test",
                "collected_at": self.rec["created_at"],
                "summary": f"model{dash}summary",
                "limitations": [f"limit{dash}one"],
                "data": {"proposal": {"diagnosis": f"proposal{dash}text"}},
            }
            paths.append(st.stage("evidence", evidence))
            self.assertIn(dash, evidence["summary"], "staging must not mutate its input")
        event_path = st.stage("events", {
            "schema_version": 1,
            "contribution_id": self.rec["contribution_id"],
            "sequence": 0,
            "at": self.rec["created_at"],
            "kind": "receipt",
            "from": {"detail": f"before{dash}receipt"},
            "to": {},
            "cause": {"type": "observation", "id": f"receipt{dash}1"},
            "revision_bumped": False,
        })
        st.write_staged()
        for path in paths + [event_path]:
            text = (self.repo / path).read_text()
            self.assertNotIn(dash, text)
            self.assertIn("--", text)

    def test_final_tree_rejects_forbidden_text_even_when_json_escapes_it(self):
        dash = chr(0x2014)
        bad = dict(self.rec, blocked_reason=f"model{dash}text")
        encoded = json.dumps(bad, ensure_ascii=True) + "\n"
        candidate = commit_files(self.repo, {self.path: encoded})
        problems = self.check(candidate).problems
        self.assertTrue(any("U+2014" in problem for problem in problems), problems)

    def test_store_roundtrip_and_event_sequence(self):
        st = state.StateStore(self.repo, self.p)
        st.stage("contributions", self.rec)
        ev = {"schema_version": 1, "contribution_id": self.rec["contribution_id"], "sequence": 0,
              "at": self.rec["created_at"], "kind": "x", "from": {}, "to": {},
              "cause": {"type": "observation", "id": None}, "revision_bumped": False}
        p1 = st.stage("events", ev)
        p2 = st.stage("events", ev)
        self.assertNotEqual(p1, p2)
        st.write_staged()
        self.assertEqual(len(st.load_all("events")), 2)
        self.assertEqual(st.next_event_sequence(self.rec["contribution_id"]), 2)
        (self.repo / self.path).write_text(json.dumps(dict(self.rec, schema_version=9)))
        with self.assertRaises(state.StateError):
            st.load_all("contributions")


class TestPublisherValidation(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = init_repo(Path(self.tmp.name) / "fork")
        self.base = commit_files(self.repo, {
            ".github/workflows/wheels.yml": "on: [push]\njobs: {}\n",
            "pyproject.toml": "[project]\nname='p'\n",
            "src/a.c": "int a;\n"})
        self.scope = publisher.Scope(allowed_globs=[".github/workflows/*", "pyproject.toml", "src/*"])

    def tearDown(self):
        self.tmp.cleanup()

    def validate(self, cand, expected=None, **kw):
        sc = publisher.Scope(**{**self.scope.__dict__, **kw})
        return publisher.validate_update(self.repo, base=self.base, expected_head=expected or self.base,
                                         candidate=cand, scope=sc)

    def test_ok_append(self):
        c = commit_files(self.repo, {".github/workflows/wheels.yml": "on: [push]\njobs: {riscv: {}}\n"},
                         msg="ci: build riscv64 wheels")
        rep = self.validate(c)
        self.assertTrue(rep.ok, rep.problems)
        self.assertTrue(rep.touches_workflows)

    def test_outside_scope_and_hostile_paths(self):
        c = commit_files(self.repo, {"setup.py": "import os\n"})
        self.assertTrue(any("outside the approved" in p for p in self.validate(c).problems))

    def test_symlink_submodule_exec(self):
        (self.repo / "src/link").symlink_to("/etc/passwd")
        git(self.repo, "add", "src/link")
        git(self.repo, "update-index", "--add", "--cacheinfo", f"160000,{self.base},src/sub")
        git(self.repo, "commit", "-q", "-m", "x")
        c = git(self.repo, "rev-parse", "HEAD")
        probs = self.validate(c).problems
        self.assertTrue(any("symlink" in p for p in probs))
        self.assertTrue(any("submodule" in p for p in probs))
        git(self.repo, "reset", "-q", "--hard", self.base)
        c = commit_files(self.repo, {"src/run.sh": "#!/bin/sh\n"}, mode=0o755)
        self.assertTrue(any("executable" in p for p in self.validate(c).problems))

    def gitlink(self, path, sha):
        git(self.repo, "update-index", "--add", "--cacheinfo", f"160000,{sha},{path}")

    def submodule_base(self):
        """A base with the submodule ``vendor/lib`` at the first base (any
        commit SHA does), recorded in ``.gitmodules``; returns another
        commit to move it to."""
        (self.repo / ".gitmodules").write_text(
            '[submodule "lib"]\n\tpath = vendor/lib\n'
            '\turl = https://github.com/example/lib.git\n')
        git(self.repo, "add", ".gitmodules")
        self.gitlink("vendor/lib", self.base)
        git(self.repo, "commit", "-q", "-m", "submodule")
        self.base = git(self.repo, "rev-parse", "HEAD")
        self.scope.allowed_globs.append("vendor/*")
        return self.base

    def commit_index(self, msg="x"):
        git(self.repo, "commit", "-q", "--allow-empty", "-m", msg)
        return git(self.repo, "rev-parse", "HEAD")

    def test_an_existing_submodule_may_move_to_another_commit(self):
        target = self.submodule_base()
        self.gitlink("vendor/lib", target)
        rep = self.validate(self.commit_index())
        self.assertTrue(rep.ok, rep.problems)
        self.assertEqual(rep.gitlinks, [{"path": "vendor/lib", "commit": target,
                                         "url": "https://github.com/example/lib.git"}])

    def test_a_submodule_update_stays_in_the_scope(self):
        target = self.submodule_base()
        self.scope.allowed_globs.remove("vendor/*")
        self.gitlink("vendor/lib", target)
        rep = self.validate(self.commit_index())
        self.assertTrue(any("outside the approved" in p for p in rep.problems), rep.problems)

    def test_a_new_submodule_is_refused(self):
        self.submodule_base()
        self.gitlink("vendor/other", self.base)
        rep = self.validate(self.commit_index())
        self.assertTrue(any("vendor/other: adding, removing or retyping a submodule" in p
                            for p in rep.problems), rep.problems)
        self.assertEqual(rep.gitlinks, [])

    def test_a_submodule_removal_is_refused(self):
        self.submodule_base()
        git(self.repo, "rm", "-q", "--cached", "vendor/lib")
        rep = self.validate(self.commit_index())
        self.assertTrue(any("vendor/lib: adding, removing" in p for p in rep.problems),
                        rep.problems)

    def test_a_gitmodules_change_is_refused(self):
        target = self.submodule_base()
        (self.repo / ".gitmodules").write_text(
            '[submodule "lib"]\n\tpath = vendor/lib\n\turl = https://github.com/evil/lib.git\n')
        git(self.repo, "add", ".gitmodules")
        self.gitlink("vendor/lib", target)
        self.scope.allowed_globs.append(".gitmodules")
        rep = self.validate(self.commit_index())
        self.assertIn(".gitmodules change not permitted", rep.problems)

    def test_a_file_never_becomes_a_submodule_nor_a_submodule_a_file(self):
        target = self.submodule_base()
        git(self.repo, "rm", "-q", "--cached", "src/a.c")
        self.gitlink("src/a.c", target)
        rep = self.validate(self.commit_index())
        self.assertTrue(any("src/a.c: adding, removing or retyping" in p for p in rep.problems),
                        rep.problems)
        git(self.repo, "reset", "-q", "--hard", self.base)
        sha = git(self.repo, "hash-object", "-w", "src/a.c")
        git(self.repo, "update-index", "--cacheinfo", f"100644,{sha},vendor/lib")
        rep = self.validate(self.commit_index())
        self.assertTrue(any("vendor/lib: adding, removing or retyping" in p for p in rep.problems),
                        rep.problems)

    def test_a_submodule_without_its_gitmodules_entry_is_refused(self):
        self.gitlink("vendor/lib", self.base)
        self.base = self.commit_index("orphan gitlink")
        self.scope.allowed_globs.append("vendor/*")
        self.gitlink("vendor/lib", self.base)
        rep = self.validate(self.commit_index())
        self.assertIn("vendor/lib: submodule has no .gitmodules entry at the base", rep.problems)

    def test_the_repository_of_a_submodule_url(self):
        for url, want in [
            ("https://github.com/bastibe/libsndfile-binaries.git", "bastibe/libsndfile-binaries"),
            ("https://github.com/bastibe/libsndfile-binaries", "bastibe/libsndfile-binaries"),
            ("https://github.com/o/r/", "o/r"),
            ("../lib.git", "example/lib"),
            ("../../other/lib", "other/lib"),
            ("./lib", None),
            ("../../../lib", None),
            ("git@github.com:o/r.git", None),
            ("ssh://git@github.com/o/r.git", None),
            ("http://github.com/o/r.git", None),
            ("https://user:pw@github.com/o/r.git", None),
            ("https://github.com.evil.org/o/r.git", None),
            ("https://github.com:443/o/r.git", None),
            ("https://github.com/o/r/tree/main", None),
            ("file:///etc", None),
            ("https://github.com/o/r?x=1", None),
        ]:
            with self.subTest(url=url):
                self.assertEqual(publisher.submodule_repository(url, "example/proj"), want)

    def test_forbidden_workflow_content(self):
        for content, what in [
            ("on: pull_request_target\n", "pull_request_target"),
            ("env:\n  T: ${{ secrets.PYPI_TOKEN }}\n", "secret"),
            ("run: echo \"${{ github.event.issue.body }}\"\n", "untrusted"),
        ]:
            with self.subTest(what):
                git(self.repo, "reset", "-q", "--hard", self.base)
                c = commit_files(self.repo, {".github/workflows/wheels.yml": "on: [push]\n" + content})
                self.assertTrue(any(what in p for p in self.validate(c).problems), what)

    PUBLISH = ("on: [push]\njobs:\n  unix:\n    steps:\n      - run: twine upload dist/*\n"
               "        env:\n          TWINE_USERNAME: ${{ secrets.TWINE_USERNAME }}\n"
               "          TWINE_PASSWORD: ${{secrets.TWINE_PASSWORD}}\n")

    def secret_base(self):
        """A base whose workflow references two secrets, and the validation
        of a candidate against it."""
        base = commit_files(self.repo, {".github/workflows/wheels.yml": self.PUBLISH},
                            msg="publish")

        def check(files, msg="ci: publish riscv64", **kw):
            c = commit_files(self.repo, files, msg=msg)
            sc = publisher.Scope(**{**self.scope.__dict__, **kw})
            return publisher.validate_update(self.repo, base=base, expected_head=base,
                                             candidate=c, scope=sc).problems
        return base, check

    def test_secret_reuse_is_per_file_and_per_name(self):
        base, check = self.secret_base()
        riscv = ("  riscv64:\n    steps:\n      - run: twine upload dist/*\n"
                 "        env:\n          TWINE_USERNAME: ${{ secrets.twine_username }}\n"
                 "          TWINE_PASSWORD: ${{ secrets.TWINE_PASSWORD }}\n"
                 "          GH: ${{ secrets.GITHUB_TOKEN }}\n")
        self.assertEqual(check({".github/workflows/wheels.yml": self.PUBLISH + riscv}), [])
        for added, what in [
            ("          PYPI: ${{ secrets.PYPI_TOKEN }}\n", "PYPI_TOKEN"),
            ("          ALL: ${{ toJSON(secrets) }}\n", "toJSON(secrets)"),
            ("          X: ${{ secrets['TWINE_PASSWORD'] }}\n", "secrets['TWINE_PASSWORD']"),
            ("          X: ${{ secrets[\"TWINE_PASSWORD\"] }}\n", "secrets[\"TWINE_PASSWORD\"]"),
            ("          X: ${{ secrets.* }}\n", "secrets.*"),
            ("  call:\n    uses: ./.github/workflows/x.yml\n    secrets: inherit\n",
             "secrets:inherit"),
        ]:
            with self.subTest(what):
                git(self.repo, "reset", "-q", "--hard", base)
                problems = check({".github/workflows/wheels.yml": self.PUBLISH + riscv + added})
                self.assertTrue(any("new secret reference" in p and what in p for p in problems),
                                problems)
        # A secret of another workflow file is a new name in this one, and a
        # new workflow file has no secret to reuse.
        for path in (".github/workflows/new.yml",):
            git(self.repo, "reset", "-q", "--hard", base)
            problems = check({path: self.PUBLISH})
            self.assertTrue(any(p.startswith(path) and "TWINE_USERNAME" in p for p in problems),
                            problems)
        git(self.repo, "reset", "-q", "--hard", base)
        self.assertEqual(check({".github/workflows/new.yml":
                                "on: [push]\nenv:\n  T: ${{ secrets.GITHUB_TOKEN }}\n"}), [])

    def test_debug_commit_adds_no_secret_reference(self):
        base, check = self.secret_base()
        scope = {"allowed_globs": ["src/*"], "debug_workflows": True}
        again = "      - env: {T: ${{ secrets.TWINE_PASSWORD }}}\n"
        problems = check({".github/workflows/wheels.yml": self.PUBLISH + again},
                         msg="{debug} run on the fork", **scope)
        self.assertTrue(any("{debug}" in p and "TWINE_PASSWORD" in p for p in problems), problems)
        git(self.repo, "reset", "-q", "--hard", base)
        self.assertEqual(check({".github/workflows/wheels.yml": self.PUBLISH + "# fork\n"},
                               msg="{debug} run on the fork", **scope), [])

    def test_credentialless_fork_does_not_reject_oidc_or_publish_syntax(self):
        content = ("on: [push]\npermissions:\n  id-token: write\nsteps:\n"
                   "  - uses: pypa/gh-action-pypi-publish@release/v1\n"
                   "  - run: twine upload dist/*\n")
        c = commit_files(self.repo, {".github/workflows/wheels.yml": content})
        problems = self.validate(c).problems
        self.assertFalse(any("OIDC" in p or "publication" in p for p in problems))

    def test_debug_commits_and_upstream_facing(self):
        commit_files(self.repo, {".github/workflows/wheels.yml": "on: [push]\n# fork\n"},
                     msg="{debug} run wheel jobs on the fork")
        c = commit_files(self.repo, {"src/a.c": "int a = 1;\n"}, msg="fix riscv64 build")
        self.assertEqual(len(publisher.debug_commits(self.repo, self.base, c)), 1)
        self.assertTrue(self.validate(c).ok)
        self.assertTrue(any("{debug}" in p for p in self.validate(c, upstream_facing=True).problems))

    def test_history_modes(self):
        h1 = commit_files(self.repo, {"src/a.c": "int a = 1;\n"})
        git(self.repo, "reset", "-q", "--hard", self.base)
        h2 = commit_files(self.repo, {"src/a.c": "int a = 2;\n"})
        self.assertTrue(any("does not descend from the expected head" in p
                            for p in self.validate(h2, expected=h1).problems))
        self.assertTrue(self.validate(h2, expected=h1, history="rewrite").ok)
        git(self.repo, "checkout", "-q", "--orphan", "x")
        orphan = commit_files(self.repo, {"src/a.c": "x\n"})
        self.assertTrue(any("approved upstream base" in p
                            for p in self.validate(orphan, history="rewrite").problems))

    def test_lease(self):
        args = publisher.lease_refspec("1" * 40, "2" * 40)
        self.assertEqual(args[0], "--force-with-lease=refs/heads/riscv64-dev:" + "2" * 40)
        with self.assertRaises(ValueError):
            publisher.lease_refspec("1" * 40, "2" * 40, ref="main")
        with self.assertRaises(ValueError):
            publisher.lease_refspec("1" * 40, "")
        # Only the upstream branch is created, with a lease that it does not
        # exist; the development branch is never created by a publication.
        self.assertEqual(publisher.lease_refspec("1" * 40, None, "riscv64"),
                         ["--force-with-lease=refs/heads/riscv64:", "1" * 40 + ":refs/heads/riscv64"])
        with self.assertRaises(ValueError):
            publisher.lease_refspec("1" * 40, None)

    def test_safe_env_ignores_user_config(self):
        env = publisher.safe_env()
        self.assertEqual(env["GIT_CONFIG_NOSYSTEM"], "1")
        self.assertNotIn("GH_TOKEN", env)
        self.assertNotIn("GITHUB_TOKEN", env)


if __name__ == "__main__":
    unittest.main()
