"""Model facts for the picker: maker, free or paid, reasoning efforts, and the Auto choice."""

from __future__ import annotations

import re

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from athena.api import RunCreate, _checked_effort
from athena.config import Settings
from athena.db import SCHEMA
from athena.providers import capabilities, refs
from athena.providers.capabilities import (
    company,
    default_effort,
    pick_auto,
    reasoning_efforts,
    tier,
)

LMH = ("low", "medium", "high")


# company ------------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("provider", "model", "expected"),
    [
        ("openrouter", "openai/gpt-6.2-sol", "openai"),
        ("openrouter", "anthropic/claude-sonnet-4.5", "anthropic"),
        ("openrouter", "google/gemini-2.5-flash", "google"),
        ("openrouter", "meta-llama/llama-4-scout:free", "meta"),
        ("openrouter", "mistralai/mistral-small-3.2", "mistral"),
        ("openrouter", "deepseek/deepseek-r1:free", "deepseek"),
        ("openrouter", "x-ai/grok-4", "xai"),
        ("openrouter", "qwen/qwen3-235b", "qwen"),
        ("openrouter", "moonshotai/kimi-k2", "moonshot"),
        ("groq", "openai/gpt-oss-20b", "openai"),
        ("openai", "gpt-6.2-sol", "openai"),
        ("openai", "o4-mini", "openai"),
        ("anthropic", "claude-sonnet-5-6", "anthropic"),
        ("groq", "llama-3.1-8b-instant", "meta"),
        ("together", "gemma-3-27b-it", "google"),
        ("mistral", "codestral-latest", "mistral"),
        ("ollama", "qwen3:8b", "qwen"),
        ("xai", "grok-3-mini", "xai"),
        ("deepseek", "deepseek-chat", "deepseek"),
        ("custom", "kimi-k2", "moonshot"),
        # Nothing in the id: the preset names the company.
        ("groq", "compound-beta", "groq"),
        ("ollama", "my-local-model", "ollama"),
        ("together", "unknown/thing", "together"),
        ("custom", "fake-llm-1", "generic"),
    ],
)
def test_company_reads_the_model_id_then_the_preset(provider, model, expected):
    assert company(provider, model) == expected
    assert expected in capabilities.COMPANIES


# tier ---------------------------------------------------------------------------------------------------
def _option(**overrides):
    base = {"ref": "openai", "provider": "openai", "model": "gpt-6.2-sol", "source": "server", "available": True,
            "default": False, "shared": True}
    return {**base, **overrides}


def test_shared_models_are_free_and_own_keys_are_paid():
    assert tier(_option()) == "free"  # server provider, under the daily free runs
    assert tier(_option(source="connection", provider="groq", shared=True)) == "free"  # admin-shared
    assert tier(_option(source="connection", provider="groq", model="llama-4", shared=False)) == "paid"
    assert tier(_option(source="connection", provider="openrouter", model="deepseek/deepseek-r1:free",
                        shared=False)) == "free"
    assert tier(_option(source="connection", provider="ollama", model="qwen3:8b", shared=False)) == "free"


# reasoning efforts --------------------------------------------------------------------------------------
def test_server_models_offer_the_configured_effort_values():
    assert reasoning_efforts("openai_responses", "openai", "gpt-6.2-sol", server=True) == (
        "none", "low", "medium", "high", "xhigh")
    assert reasoning_efforts("anthropic", "anthropic", "claude-sonnet-5-6", server=True) == (
        "low", "medium", "high", "xhigh", "max")


@pytest.mark.parametrize(
    ("family", "provider", "model", "expected"),
    [
        ("openai_responses", "openai", "o3", LMH),
        ("openai_responses", "openai", "o4-mini", LMH),
        ("openai_responses", "openai", "gpt-5-mini", LMH),
        ("openai_responses", "openai", "gpt-6.2-sol", LMH),
        ("openai_responses", "openai", "gpt-4.1", ()),
        ("openai_responses", "openai", "gpt-4o-mini", ()),
        ("anthropic", "anthropic", "claude-opus-4-5-20251101", LMH),
        ("anthropic", "anthropic", "claude-sonnet-4-6", LMH),
        ("anthropic", "anthropic", "claude-sonnet-5-6", LMH),
        ("anthropic", "anthropic", "claude-opus-4-20250514", ()),
        ("anthropic", "anthropic", "claude-3-7-sonnet-20250219", ()),
        ("chat_completions", "groq", "openai/gpt-oss-120b", LMH),
        ("chat_completions", "ollama", "gpt-oss:20b", LMH),
        ("chat_completions", "xai", "grok-3-mini", ("low", "high")),
        ("chat_completions", "xai", "grok-3-mini-fast", ("low", "high")),
        ("chat_completions", "xai", "grok-4", ()),
        ("chat_completions", "openrouter", "openai/o3-mini", LMH),
        ("chat_completions", "openrouter", "openai/gpt-5", LMH),
        ("chat_completions", "openrouter", "anthropic/claude-sonnet-4.5", LMH),
        ("chat_completions", "openrouter", "anthropic/claude-3.5-sonnet", ()),
        ("chat_completions", "openrouter", "google/gemini-2.5-flash", LMH),
        ("chat_completions", "openrouter", "google/gemini-3-pro", LMH),
        ("chat_completions", "openrouter", "google/gemini-2.0-flash-exp:free", ()),
        ("chat_completions", "openrouter", "x-ai/grok-4", LMH),
        ("chat_completions", "openrouter", "deepseek/deepseek-r1:free", LMH),
        ("chat_completions", "openrouter", "qwen/qwen3-235b-a22b", LMH),
        ("chat_completions", "openrouter", "meta-llama/llama-4-scout", ()),
        ("chat_completions", "groq", "llama-3.1-8b-instant", ()),
        ("chat_completions", "custom", "fake-llm-1", ()),
    ],
)
def test_connection_reasoning_efforts_follow_the_model_family(family, provider, model, expected):
    assert reasoning_efforts(family, provider, model) == expected


def test_default_effort_prefers_the_configured_value_then_medium_then_the_middle():
    assert default_effort(("none", "low", "medium", "high", "xhigh"), "high") == "high"
    assert default_effort(LMH, "xhigh") == "medium"  # configured value not offered by this model
    assert default_effort(LMH) == "medium"
    assert default_effort(("low", "high")) == "high"
    assert default_effort(()) is None


def test_configured_effort_comes_from_the_family_setting():
    settings = Settings(openai_reasoning_effort="low", anthropic_effort="max")
    assert capabilities.configured_effort("openai_responses", settings) == "low"
    assert capabilities.configured_effort("anthropic", settings) == "max"
    assert capabilities.configured_effort("chat_completions", settings) is None


# auto ---------------------------------------------------------------------------------------------------
def test_auto_picks_an_efficient_free_model():
    options = [
        _option(ref="openai", default=True),
        _option(ref="anthropic", provider="anthropic", model="claude-sonnet-5-6"),
        _option(ref="c/big", source="connection", provider="groq", model="llama-3.3-70b-versatile", shared=True),
        _option(ref="c/small", source="connection", provider="groq", model="llama-3.1-8b-instant", shared=True),
        _option(ref="c/paid", source="connection", provider="openai", model="gpt-5-nano", shared=False),
        _option(ref="c/off", source="connection", provider="groq", model="gemini-flash", shared=True,
                available=False),
    ]
    assert pick_auto(options)["ref"] == "c/small"


def test_auto_prefers_the_server_default_then_catalog_order():
    options = [_option(ref="anthropic", provider="anthropic", model="claude-sonnet-5-6"),
               _option(ref="openai", default=True)]
    assert pick_auto(options)["ref"] == "openai"
    no_default = [_option(ref="anthropic", provider="anthropic", model="claude-sonnet-5-6"), _option(ref="openai")]
    assert pick_auto(no_default)["ref"] == "anthropic"


def test_auto_does_not_match_hints_inside_words():
    options = [_option(ref="g", source="connection", provider="together", model="gemini-pro", shared=True),
               _option(ref="openai", default=True)]
    assert pick_auto(options)["ref"] == "openai"  # "gemini" holds "mini" but is not a small model


def test_auto_skips_shared_models_once_the_daily_free_runs_are_used():
    options = [
        _option(ref="openai", default=True),
        _option(ref="c/shared", source="connection", provider="groq", model="llama-3.1-8b-instant", shared=True),
        _option(ref="c/local", source="connection", provider="ollama", model="llama3", shared=False),
        _option(ref="c/or", source="connection", provider="openrouter", model="google/gemma-3-4b:free",
                shared=False),
    ]
    assert pick_auto(options)["ref"] == "c/shared"
    assert pick_auto(options, shared_quota_left=False)["ref"] == "c/local"
    assert pick_auto(options[:1], shared_quota_left=False) is None


def test_auto_is_none_without_a_free_model():
    assert pick_auto([]) is None
    assert pick_auto([_option(shared=False, source="connection", provider="groq", model="llama-3.1-8b-instant"),
                      _option(ref="anthropic", available=False)]) is None


# refs and request body ----------------------------------------------------------------------------------
def test_auto_is_a_request_value_never_a_stored_ref():
    assert refs.AUTO == "auto"
    with pytest.raises(ValueError):
        refs.parse(refs.AUTO)


def test_unsupported_effort_is_refused_for_a_chosen_model_and_dropped_for_auto():
    assert _checked_effort("high", LMH, "o3") == "high"
    assert _checked_effort(None, (), "llama") is None
    with pytest.raises(HTTPException):
        _checked_effort("high", (), "llama")
    with pytest.raises(HTTPException):
        _checked_effort("max", LMH, "o3")
    # Auto may resolve to another model than the page showed; the run then uses that model's setting.
    assert _checked_effort("high", (), "llama", auto=True) is None
    assert _checked_effort("max", LMH, "o3", auto=True) is None
    assert _checked_effort("low", LMH, "o3", auto=True) == "low"


def test_database_effort_check_matches_the_efforts():
    check = next(s for s in SCHEMA if "runs_reasoning_effort_check CHECK" in s)
    assert tuple(re.findall(r"'([a-z]+)'", check)) == capabilities.EFFORTS


def test_run_create_accepts_known_efforts_only():
    assert RunCreate(task="t", model_ref="auto", reasoning_effort="high").reasoning_effort == "high"
    assert RunCreate(task="t").reasoning_effort is None
    with pytest.raises(ValidationError):
        RunCreate(task="t", reasoning_effort="extreme")
