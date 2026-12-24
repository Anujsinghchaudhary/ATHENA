"""Builds the provider stack for a run: adapter -> optional replay -> retries and tracing."""

from __future__ import annotations

from typing import Any

import httpx2

from athena.config import ProviderName, Settings
from athena.connections.catalog import BY_KEY
from athena.connections.urls import UnsafeUrl, normalize
from athena.providers.anthropic_provider import AnthropicMessagesProvider
from athena.providers.base import LLMProvider, PermanentProviderError, ResilientProvider
from athena.providers.chat_completions import ChatCompletionsProvider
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
    provider: ProviderName, settings: Settings, *, http_client: httpx2.Client | None = None,
    reasoning_effort: str | None = None,
) -> LLMProvider:
    """``reasoning_effort``: the run's choice; None keeps the ATHENA_* setting."""
    key = _api_key(settings, provider)
    adapter: LLMProvider
    if provider == "openai":
        adapter = OpenAIResponsesProvider(
            model=settings.openai_model,
            api_key=key,
            reasoning_effort=reasoning_effort or settings.openai_reasoning_effort,
            timeout_s=settings.llm_timeout_s,
            http_client=http_client,
        )
    else:
        adapter = AnthropicMessagesProvider(
            model=settings.anthropic_model,
            api_key=key,
            effort=reasoning_effort or settings.anthropic_effort,
            timeout_s=settings.llm_timeout_s,
            http_client=http_client,
        )
    if settings.llm_mode in ("replay", "record"):
        adapter = ReplayingProvider(adapter, cassette_dir=settings.cassette_dir, record=settings.llm_mode == "record")
    return ResilientProvider(adapter, max_attempts=settings.llm_max_attempts)


def build_connection_provider(
    connection: dict[str, Any], api_key: str, model: str, settings: Settings,
    *, http_client: httpx2.Client | None = None, reasoning_effort: str | None = None,
) -> LLMProvider:
    """An adapter for a saved connection. The base URL is checked again here (DNS can change after saving)."""
    preset = BY_KEY.get(connection["preset"])
    if preset is None:
        raise PermanentProviderError(f"connection {connection['name']!r} uses an unknown provider")
    if not preset.runnable:
        raise PermanentProviderError(
            f"{preset.label} connections cannot run ATHENA tasks: their API does not accept function tools"
        )
    if model not in connection["models"]:
        raise PermanentProviderError(f"{connection['name']} does not offer the model {model!r} (verify it again)")
    try:
        base_url = normalize(connection["base_url"])
    except UnsafeUrl as exc:
        raise PermanentProviderError(f"connection {connection['name']!r}: {exc}") from exc
    if http_client is None:
        # The SDKs follow redirects by default; a provider could then bounce a request (prompts included) to an
        # address the URL guard refuses. A 3xx reply fails the call instead.
        http_client = httpx2.Client(timeout=settings.llm_timeout_s, follow_redirects=False)
    adapter: LLMProvider
    if preset.family == "openai_responses":
        adapter = OpenAIResponsesProvider(model=model, api_key=api_key,
                                          reasoning_effort=reasoning_effort or settings.openai_reasoning_effort,
                                          timeout_s=settings.llm_timeout_s, http_client=http_client, base_url=base_url)
    elif preset.family == "anthropic":
        adapter = AnthropicMessagesProvider(model=model, api_key=api_key,
                                            effort=reasoning_effort or settings.anthropic_effort,
                                            timeout_s=settings.llm_timeout_s, http_client=http_client,
                                            base_url=base_url)
    else:
        adapter = ChatCompletionsProvider(name=preset.key, model=model, base_url=base_url, api_key=api_key,
                                          timeout_s=settings.llm_timeout_s, http_client=http_client,
                                          reasoning_effort=reasoning_effort)
    return ResilientProvider(adapter, max_attempts=settings.llm_max_attempts)
