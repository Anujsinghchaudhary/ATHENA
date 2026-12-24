"""The API providers a user can connect from the console.

``family`` decides which adapter talks to the provider:

* ``openai_responses``: OpenAI Responses API (``OpenAIResponsesProvider``).
* ``anthropic``: Anthropic Messages API (``AnthropicMessagesProvider``).
* ``chat_completions``: any OpenAI-compatible Chat Completions API with tool calling (``ChatCompletionsProvider``).
* ``kiro_crew``: a Kiro Crew gateway. Its API is OpenAI Responses-shaped but does not accept function tools
  (``422 capability_unavailable``), and ATHENA's agents work only through tool calls, so Kiro connections can be
  verified and their agents listed, but they cannot run ATHENA tasks.

Base URLs were checked against each provider on 2026-12-24 (each answered ``401`` without a key).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

Family = Literal["openai_responses", "anthropic", "chat_completions", "kiro_crew"]


@dataclass(frozen=True)
class ProviderPreset:
    key: str
    label: str
    family: Family
    base_url: str
    description: str
    icon: str
    key_required: bool = True
    base_url_editable: bool = False
    key_placeholder: str = "Paste your API key"
    key_url: str | None = None
    # Endpoint (relative to base_url) that fails without a valid key. None: listing models proves the key.
    auth_check_path: str | None = None
    runnable: bool = True
    note: str | None = None

    @property
    def admin_only(self) -> bool:
        """Presets with an editable URL make the server call any address, including the owner's LAN."""
        return self.base_url_editable


PRESETS: tuple[ProviderPreset, ...] = (
    ProviderPreset(
        key="openai", label="OpenAI", family="openai_responses", base_url="https://api.openai.com/v1",
        description="GPT models through the Responses API.", icon=":material/bolt:",
        key_placeholder="sk-...", key_url="https://platform.openai.com/api-keys",
    ),
    ProviderPreset(
        key="anthropic", label="Anthropic", family="anthropic", base_url="https://api.anthropic.com",
        description="Claude models through the Messages API.", icon=":material/psychology:",
        key_placeholder="sk-ant-...", key_url="https://platform.claude.com/settings/keys",
    ),
    ProviderPreset(
        key="kiro", label="Kiro", family="kiro_crew", base_url="http://host.docker.internal:5476/v1",
        description="A Kiro Crew gateway on this machine (kirocrew gateway).", icon=":material/smart_toy:",
        base_url_editable=True, key_placeholder="Output of: kirocrew token --bearer",
        key_url="https://kiro.dev/docs/crew/api/", runnable=False,
        note="Kiro's API does not accept function tools yet, and ATHENA's agents work through tool calls. You can "
        "connect and verify a Kiro Crew gateway and see its agents, but runs need another provider. Kiro API keys "
        "(ksk_...) only sign in the Kiro CLI; Kiro offers no model API for them.",
    ),
    ProviderPreset(
        key="openrouter", label="OpenRouter", family="chat_completions", base_url="https://openrouter.ai/api/v1",
        description="Hundreds of models from many labs with one key.", icon=":material/hub:",
        key_placeholder="sk-or-...", key_url="https://openrouter.ai/keys", auth_check_path="/key",
    ),
    ProviderPreset(
        key="groq", label="Groq", family="chat_completions", base_url="https://api.groq.com/openai/v1",
        description="Fast open-weight models.", icon=":material/speed:",
        key_placeholder="gsk_...", key_url="https://console.groq.com/keys",
    ),
    ProviderPreset(
        key="mistral", label="Mistral", family="chat_completions", base_url="https://api.mistral.ai/v1",
        description="Mistral and Codestral models.", icon=":material/air:",
        key_url="https://console.mistral.ai/api-keys",
    ),
    ProviderPreset(
        key="together", label="Together AI", family="chat_completions", base_url="https://api.together.xyz/v1",
        description="Open-weight models on serverless endpoints.", icon=":material/group_work:",
        key_url="https://api.together.ai/settings/api-keys",
    ),
    ProviderPreset(
        key="deepseek", label="DeepSeek", family="chat_completions", base_url="https://api.deepseek.com",
        description="DeepSeek chat and reasoning models.", icon=":material/water:",
        key_placeholder="sk-...", key_url="https://platform.deepseek.com/api_keys",
    ),
    ProviderPreset(
        key="xai", label="xAI", family="chat_completions", base_url="https://api.x.ai/v1",
        description="Grok models.", icon=":material/rocket_launch:",
        key_placeholder="xai-...", key_url="https://console.x.ai",
    ),
    ProviderPreset(
        key="ollama", label="Ollama", family="chat_completions", base_url="http://host.docker.internal:11434/v1",
        description="Local models on this machine. No key needed.", icon=":material/computer:",
        key_required=False, base_url_editable=True, key_placeholder="Not needed for a local server",
        key_url="https://docs.ollama.com/api/openai-compatibility",
    ),
    ProviderPreset(
        key="custom", label="Other (OpenAI-compatible)", family="chat_completions", base_url="",
        description="Any server with an OpenAI-compatible Chat Completions API.", icon=":material/tune:",
        key_required=False, base_url_editable=True,
        note="The model must support tool calling.",
    ),
)

BY_KEY: dict[str, ProviderPreset] = {preset.key: preset for preset in PRESETS}


def preset(key: str) -> ProviderPreset:
    try:
        return BY_KEY[key]
    except KeyError as exc:
        raise ValueError(f"unknown provider {key!r}") from exc
