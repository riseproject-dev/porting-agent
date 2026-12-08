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
