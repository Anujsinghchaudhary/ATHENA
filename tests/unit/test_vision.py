"""Which models can see images (athena.providers.capabilities.supports_vision)."""

from __future__ import annotations

import pytest

from athena.providers.capabilities import supports_vision


@pytest.mark.parametrize(("family", "provider", "model", "expected"), [
    # Server models (the configured OpenAI and Anthropic models)
    ("openai_responses", "openai", "gpt-6.2-sol", True),
    ("anthropic", "anthropic", "claude-sonnet-5-6", True),
    # OpenAI
    ("openai_responses", "openai", "gpt-4o", True),
    ("openai_responses", "openai", "gpt-4o-mini", True),
    ("openai_responses", "openai", "gpt-4.1-nano", True),
    ("openai_responses", "openai", "gpt-5", True),
    ("openai_responses", "openai", "o3", True),
    ("openai_responses", "openai", "o4-mini", True),
    ("openai_responses", "openai", "o1", True),
    ("openai_responses", "openai", "o1-mini", False),
    ("openai_responses", "openai", "o3-mini", False),
    ("openai_responses", "openai", "gpt-3.5-turbo", False),
    ("openai_responses", "openai", "gpt-4o-audio-preview", False),
    ("openai_responses", "openai", "gpt-4o-mini-transcribe", False),
    ("openai_responses", "openai", "gpt-4o-realtime-preview", False),
    ("openai_responses", "openai", "text-embedding-3-small", False),
    # Anthropic: every Claude from the 3 family on
    ("anthropic", "anthropic", "claude-3-haiku-20240307", True),
    ("anthropic", "anthropic", "claude-3-5-sonnet-latest", True),
    ("anthropic", "anthropic", "claude-opus-4-1", True),
    ("anthropic", "anthropic", "claude-2.1", False),
    ("anthropic", "anthropic", "claude-instant-1.2", False),
    # OpenAI-compatible connections: only models known to take images
    ("chat_completions", "openrouter", "openai/gpt-4o", True),
    ("chat_completions", "openrouter", "anthropic/claude-sonnet-4.5", True),
    ("chat_completions", "openrouter", "google/gemini-2.5-flash", True),
    ("chat_completions", "openrouter", "meta-llama/llama-4-maverick", True),
    ("chat_completions", "openrouter", "openai/gpt-oss-120b", False),
    ("chat_completions", "openrouter", "deepseek/deepseek-r1", False),
    ("chat_completions", "groq", "meta-llama/llama-4-scout-17b-16e-instruct", True),
    ("chat_completions", "groq", "llama-3.3-70b-versatile", False),
    ("chat_completions", "mistral", "pixtral-large-latest", True),
    ("chat_completions", "mistral", "mistral-large-latest", False),
    ("chat_completions", "ollama", "llava:13b", True),
    ("chat_completions", "ollama", "qwen2.5vl:7b", True),
    ("chat_completions", "ollama", "gemma3:4b", True),
    ("chat_completions", "ollama", "llama3.2-vision", True),
    ("chat_completions", "ollama", "llama3.1:8b", False),
    ("chat_completions", "xai", "grok-4", True),
    ("chat_completions", "xai", "grok-3-mini", False),
    ("chat_completions", "custom", "my-finetune", False),
    ("kiro_crew", "kiro", "gpt-4o", False),
])
def test_supports_vision(family, provider, model, expected):
    assert supports_vision(family, provider, model) is expected
