# SPDX-FileCopyrightText: 2026 The RISE Project
# SPDX-License-Identifier: MIT
"""Runtime contract for provider authentication separated from model tools."""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).parents[1]
EXTENSION = ROOT / "extensions/provider-credentials.ts"
PLANNER = ROOT / ".github/workflows/planner.md"
WORKER = ROOT / ".github/workflows/worker.md"
PLANNER_LOCK = ROOT / ".github/workflows/planner.lock.yml"
WORKER_LOCK = ROOT / ".github/workflows/worker.lock.yml"


class TestProviderCredentialsExtension(unittest.TestCase):
    def test_extension_registers_both_keys_then_deletes_tool_environment(self):
        source = EXTENSION.read_text()
        executable = (
            source.replace(
                'import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";\n', ""
            )
            .replace("export default function", "function")
            .replace(": ExtensionAPI", "")
            .replace(": any", "")
            .replace(": void", "")
        )
        self.assertNotIn("import type", executable)
        self.assertNotIn("export default", executable)

        with tempfile.TemporaryDirectory() as temporary:
            harness = Path(temporary) / "contract.cjs"
            harness.write_text(
                executable
                + """
const registered = [];
registerProviderCredentials({
  registerProvider(name, config) {
    registered.push({ name, apiKey: config.apiKey, api: config.api });
  },
  on() {},
});
console.log(JSON.stringify({
  registered,
  environmentHasAnthropicKey: "ANTHROPIC_API_KEY" in process.env,
  environmentHasGeminiKey: "GEMINI_API_KEY" in process.env,
}));
"""
            )
            environment = os.environ.copy()
            environment["ANTHROPIC_API_KEY"] = "anthropic-secret"
            environment["GEMINI_API_KEY"] = "gemini-secret"
            result = subprocess.run(
                ["node", str(harness)],
                env=environment,
                check=True,
                capture_output=True,
                text=True,
            )

        contract = json.loads(result.stdout)
        self.assertEqual(
            contract["registered"],
            [
                {
                    "name": "anthropic",
                    "apiKey": "anthropic-secret",
                    "api": "anthropic-messages",
                },
                {
                    "name": "google",
                    "apiKey": "gemini-secret",
                    "api": "google-generative-ai",
                },
            ],
        )
        self.assertFalse(contract["environmentHasAnthropicKey"])
        self.assertFalse(contract["environmentHasGeminiKey"])

    def test_answered_session_exit_code_is_kept_at_success(self):
        source = EXTENSION.read_text()
        executable = (
            source.replace(
                'import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";\n', ""
            )
            .replace("export default function", "function")
            .replace(": ExtensionAPI", "")
            .replace(": any", "")
            .replace(": void", "")
        )
        cases = {
            "answered": ('{role:"assistant",stopReason:"stop"}', 0),
            "failed_last": ('{role:"assistant",stopReason:"error"}', 1),
            "none": (None, 1),
        }
        for name, (message, expected) in cases.items():
            with self.subTest(case=name), tempfile.TemporaryDirectory() as temporary:
                harness = Path(temporary) / "exit.cjs"
                emit = (
                    f"handlers.message_end({{message:{message}}});" if message else ""
                )
                harness.write_text(
                    executable
                    + """
const handlers = {};
registerProviderCredentials({
  registerProvider() {},
  on(name, handler) { handlers[name] = handler; },
});
"""
                    + emit
                    + "\nprocess.exitCode = 1;\n"
                )
                result = subprocess.run(["node", str(harness)], capture_output=True)
                self.assertEqual(result.returncode, expected)

    def test_missing_credentials_are_deleted_without_empty_provider_registration(self):
        source = EXTENSION.read_text()
        self.assertIn("if (anthropicApiKey)", source)
        self.assertIn("if (geminiApiKey)", source)
        self.assertLess(
            source.index("delete process.env.ANTHROPIC_API_KEY"),
            source.index("if (anthropicApiKey)"),
        )
        self.assertLess(
            source.index("delete process.env.GEMINI_API_KEY"),
            source.index("if (geminiApiKey)"),
        )


class TestWorkflowProviderCredentialBoundary(unittest.TestCase):
    def source(self, path: Path) -> dict:
        return yaml.safe_load(path.read_text().split("---", 2)[1])

    def test_both_workflows_install_and_load_the_extension(self):
        planner = self.source(PLANNER)
        self.assertIn("./extensions/provider-credentials.ts", planner["engine"]["extensions"])
        planner_settings = json.loads(planner["engine"]["config"])["settings"]
        self.assertNotIn("extensions", planner_settings)

        worker = self.source(WORKER)
        worker_settings = json.loads(worker["engine"]["config"])["settings"]
        self.assertNotIn("extensions", worker_settings)
        install = next(
            step
            for step in worker["pre-agent-steps"]
            if "credential-free unsandboxed engine wrapper" in step.get("name", "")
        )
        self.assertIn(
            "for extension in ./extensions/provider-credentials.ts ", install["run"]
        )

    def test_generated_workflows_use_gemini_without_exposing_keys_to_tools(self):
        for path in (PLANNER_LOCK, WORKER_LOCK):
            with self.subTest(workflow=path.name):
                lock = yaml.safe_load(path.read_text())
                execute = next(
                    step
                    for step in lock["jobs"]["agent"]["steps"]
                    if step.get("name") == "Execute Pi CLI"
                )
                self.assertEqual(
                    execute["env"]["GEMINI_API_KEY"], "${{ secrets.GEMINI_API_KEY }}"
                )
                self.assertNotIn("ANTHROPIC_API_KEY", execute["env"])

    def test_worker_keeps_provider_keys_for_the_extension_and_blocks_gh_act_inheritance(self):
        worker = self.source(WORKER)
        wrapper = next(
            step
            for step in worker["pre-agent-steps"]
            if "credential-free unsandboxed engine wrapper" in step.get("name", "")
        )["run"]
        self.assertNotIn("unset ANTHROPIC_API_KEY", wrapper)
        self.assertNotIn("unset GEMINI_API_KEY", wrapper)
        gh_act_setup = next(
            step
            for step in worker["pre-agent-steps"]
            if step.get("name") == "Install pinned gh-act when available"
        )["run"]
        self.assertIn(
            "unset GITHUB_TOKEN GH_TOKEN ANTHROPIC_API_KEY GEMINI_API_KEY",
            gh_act_setup,
        )


if __name__ == "__main__":
    unittest.main()
