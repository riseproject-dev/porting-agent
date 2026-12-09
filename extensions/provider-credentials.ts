// SPDX-FileCopyrightText: 2026 The RISE Project
// SPDX-License-Identifier: MIT

import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

/**
 * Register provider credentials inside Pi, then keep them out of tool subprocesses.
 *
 * Each provider captures its variable before deleting it so both remain
 * available when a workflow supplies both credentials.
 */
export default function registerProviderCredentials(pi: ExtensionAPI): void {
	registerAnthropicProviderCrendetials(pi);
	registerGeminiProviderCrendetials(pi);
	keepExitCodeOfAnsweredSession(pi);
}

/**
 * The gh-aw provider extension counts successful provider responses from the
 * `after_provider_response` event and sets exit code 1 when it counts none.
 * The Google SDK transport never fires that event, so a session the provider
 * answered in full would still fail its agent job. Once a session has settled
 * with answered assistant turns and its last turn is not an error, the exit
 * code reflects that session again. A session with no answer keeps exit code 1.
 */
function keepExitCodeOfAnsweredSession(pi: ExtensionAPI): void {
	let answered = false;
	let lastTurnFailed = false;

	pi.on("message_end", (event: any) => {
		const message = event?.message;
		if (message?.role !== "assistant") {
			return;
		}
		lastTurnFailed = message.stopReason === "error";
		if (!lastTurnFailed) {
			answered = true;
		}
	});

	process.on("exit", () => {
		if (answered && !lastTurnFailed && process.exitCode === 1) {
			process.exitCode = 0;
		}
	});
}

function registerAnthropicProviderCrendetials(pi: ExtensionAPI): void {
	const anthropicApiKey = process.env.ANTHROPIC_API_KEY;

	delete process.env.ANTHROPIC_API_KEY;

	if (anthropicApiKey) {
		pi.registerProvider("anthropic", {
			apiKey: anthropicApiKey,
			api: "anthropic-messages",
		});
	}
}

function registerGeminiProviderCrendetials(pi: ExtensionAPI): void {
	const geminiApiKey = process.env.GEMINI_API_KEY;

	delete process.env.GEMINI_API_KEY;

	if (geminiApiKey) {
		pi.registerProvider("google", {
			apiKey: geminiApiKey,
			api: "google-generative-ai",
		});
	}
}
