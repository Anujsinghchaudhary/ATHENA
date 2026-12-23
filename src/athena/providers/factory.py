"""Builds the provider stack for a run: adapter -> optional replay -> retries and tracing."""

from __future__ import annotations

import httpx2

from athena.config import ProviderName, Settings
from athena.providers.anthropic_provider import AnthropicMessagesProvider
from athena.providers.base import LLMProvider, PermanentProviderError, ResilientProvider
from athena.providers.openai_provider import OpenAIResponsesProvider
from athena.providers.replay import ReplayingProvider

# Requests never leave the process in replay mode, but the SDKs refuse to start without a key.
_REPLAY_PLACEHOLDER_KEY = "replay-mode-placeholder"


def _api_key(settings: Settings, provider: ProviderName) -> str:
    secret = settings.openai_api_key if provider == "openai" else settings.anthropic_api_key
    if secret is not None and secret.get_secret_value():
        return secret.get_secret_value()
    if settings.llm_mode == "replay":
        return _REPLAY_PLACEHOLDER_KEY
    env_name = "OPENAI_API_KEY" if provider == "openai" else "ANTHROPIC_API_KEY"
    raise PermanentProviderError(f"{env_name} is not set (ATHENA_LLM_MODE={settings.llm_mode})")


def build_provider(
    provider: ProviderName, settings: Settings, *, http_client: httpx2.Client | None = None
) -> LLMProvider:
    key = _api_key(settings, provider)
    adapter: LLMProvider
    if provider == "openai":
        adapter = OpenAIResponsesProvider(
            model=settings.openai_model,
            api_key=key,
            reasoning_effort=settings.openai_reasoning_effort,
            timeout_s=settings.llm_timeout_s,
            http_client=http_client,
        )
    else:
        adapter = AnthropicMessagesProvider(
            model=settings.anthropic_model,
            api_key=key,
            effort=settings.anthropic_effort,
            timeout_s=settings.llm_timeout_s,
            http_client=http_client,
        )
    if settings.llm_mode in ("replay", "record"):
        adapter = ReplayingProvider(adapter, cassette_dir=settings.cassette_dir, record=settings.llm_mode == "record")
    return ResilientProvider(adapter, max_attempts=settings.llm_max_attempts)
