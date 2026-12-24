"""What the model picker shows for each model: its maker (for the logo), free or paid, and the reasoning efforts
it accepts. Also the model ``Auto`` picks. Pure functions over model ids and option dicts: no I/O.

The effort tables are deliberately small and conservative: offering an effort the provider rejects turns into a
failed run, while leaving one out only hides a setting.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any, Literal, get_args

from athena.config import Settings

Tier = Literal["free", "paid"]
# Every value a run may ask for (the union of the providers' values). Stored in runs.reasoning_effort.
ReasoningEffort = Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"]
EFFORTS: tuple[str, ...] = get_args(ReasoningEffort)

COMPANIES = ("openai", "anthropic", "google", "meta", "mistral", "deepseek", "xai", "qwen", "moonshot", "groq",
             "openrouter", "together", "ollama", "generic")

# OpenRouter-style "vendor/model" ids name the maker before the slash.
_VENDORS = {"openai": "openai", "anthropic": "anthropic", "google": "google", "meta-llama": "meta",
            "mistralai": "mistral", "deepseek": "deepseek", "x-ai": "xai", "qwen": "qwen", "moonshotai": "moonshot"}
# Bare ids, checked in order.
_ID_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = tuple((re.compile(p), c) for p, c in (
    (r"^(gpt|chatgpt|o[1-9])\b|gpt-oss", "openai"),
    (r"claude", "anthropic"),
    (r"gemini|gemma", "google"),
    (r"llama", "meta"),
    (r"mistral|mixtral|codestral|magistral|ministral|devstral", "mistral"),
    (r"deepseek", "deepseek"),
    (r"grok", "xai"),
    (r"qwen|qwq", "qwen"),
    (r"kimi|moonshot", "moonshot"),
))

_LMH = ("low", "medium", "high")
# Server providers accept every value of their ATHENA_* setting (athena.config).
_SERVER_EFFORTS = {
    "openai": get_args(Settings.model_fields["openai_reasoning_effort"].annotation),
    "anthropic": get_args(Settings.model_fields["anthropic_effort"].annotation),
}
# OpenAI reasoning models (o-series, GPT-5 onward) take reasoning.effort low/medium/high
# (platform.openai.com/docs/guides/reasoning). Newer values (none, xhigh) vary by model, so they are left out.
_OPENAI_REASONING = re.compile(r"^(o[1-9]|gpt-([5-9]|\d{2}))")
# Claude's effort parameter starts with the 4.5 generation (docs.claude.com, "Effort").
_CLAUDE_VERSION = re.compile(r"claude-(?:[a-z]+-)?(\d+)(?:[-.](\d{1,2})(?!\d))?")
# OpenRouter normalizes reasoning.effort for these families (openrouter.ai/docs/use-cases/reasoning-tokens).
_OPENROUTER_REASONING = tuple(re.compile(p) for p in (
    r"^openai/(o[1-9]|gpt-([5-9]|\d{2})|gpt-oss)", r"^google/gemini-(2\.5|[3-9])", r"^x-ai/grok-",
    r"^deepseek/deepseek-r1", r"^qwen/qwen3",
))
# xAI: only grok-3-mini takes reasoning_effort, as low or high (docs.x.ai, "Reasoning").
_XAI_EFFORTS = (re.compile(r"^grok-3-mini"), ("low", "high"))

# Words in a model id that mark a small, fast, cheap model. Matched as whole tokens ("gemini" is not "mini").
_EFFICIENT = frozenset({"mini", "nano", "flash", "lite", "haiku", "small", "instant", "fast", "8b", "7b", "20b"})
_TOKEN_SPLIT = re.compile(r"[-_/.:\s]+")

# Image input (athena.images). Like the effort tables these only say yes for models documented to take images: a
# false yes fails the run at the provider, a false no only replaces the image with a placeholder.
# OpenAI: GPT-4o, GPT-4.1, GPT-4 Turbo, GPT-4.5, GPT-5 onward, o1, o3, o4 (platform.openai.com/docs/guides/images).
_OPENAI_VISION = re.compile(r"^(chatgpt-4o|gpt-4o|gpt-4\.1|gpt-4\.5|gpt-4-turbo|gpt-([5-9]|\d{2})|o1(?!-mini)|"
                            r"o3(?!-mini)|o4)")
_OPENAI_NO_IMAGES = re.compile(r"audio|realtime|transcribe|tts|embedding|search|gpt-oss")
# Open-weight and other families with image input, as named by OpenRouter, Groq, Mistral, xAI and Ollama.
_OPEN_VISION = tuple(re.compile(p) for p in (
    r"gemini", r"gemma-?3", r"llama-?4", r"llama-?3\.2.*vision", r"pixtral", r"llava", r"bakllava", r"qwen[\d.]*-?vl",
    r"minicpm-v", r"grok-(4|2-vision)", r"moondream",
))


def _claude_has_vision(model: str) -> bool:
    found = _CLAUDE_VERSION.search(model)
    return found is not None and int(found.group(1)) >= 3


def _openai_has_vision(model: str) -> bool:
    return bool(_OPENAI_VISION.search(model)) and not _OPENAI_NO_IMAGES.search(model)


def supports_vision(family: str, provider: str, model: str) -> bool:
    """Whether the model accepts images in user messages."""
    model_id = model.lower()
    if family == "openai_responses":
        return _openai_has_vision(model_id)
    if family == "anthropic":
        return _claude_has_vision(model_id)
    if family != "chat_completions":
        return False
    vendor, sep, rest = model_id.partition("/")
    if sep and vendor == "openai":
        return _openai_has_vision(rest)
    if sep and vendor == "anthropic":
        return _claude_has_vision(rest)
    if model_id.startswith("gpt-") or re.match(r"o[1-9]", model_id):
        return _openai_has_vision(model_id)
    if "claude" in model_id:
        return _claude_has_vision(model_id)
    return any(pattern.search(model_id) for pattern in _OPEN_VISION)


def company(provider: str, model: str) -> str:
    """The logo key for a model: from the model id first, else from the provider preset, else ``generic``."""
    model_id = model.lower()
    vendor, sep, _ = model_id.partition("/")
    if sep and vendor in _VENDORS:
        return _VENDORS[vendor]
    for pattern, maker in _ID_PATTERNS:
        if pattern.search(model_id):
            return maker
    return provider if provider in COMPANIES else "generic"


def tier(option: Mapping[str, Any]) -> Tier:
    """Free: shared models (they run under the daily free runs), OpenRouter ``:free`` variants and local Ollama.
    Paid: everything else, billed to the user's own API key."""
    if option.get("shared") or str(option.get("model", "")).endswith(":free") or option.get("provider") == "ollama":
        return "free"
    return "paid"


def _claude_has_effort(model: str) -> bool:
    found = _CLAUDE_VERSION.search(model)
    if found is None:
        return False
    major, minor = int(found.group(1)), int(found.group(2) or 0)
    return (major, minor) >= (4, 5)


def reasoning_efforts(family: str, provider: str, model: str, *, server: bool = False) -> tuple[str, ...]:
    """The efforts a model accepts, lowest first. Empty: the model has no reasoning effort setting."""
    model_id = model.lower()
    if server:
        return tuple(_SERVER_EFFORTS.get(provider, ()))
    if family == "openai_responses":
        return _LMH if _OPENAI_REASONING.search(model_id) else ()
    if family == "anthropic":
        return _LMH if _claude_has_effort(model_id) else ()
    if family != "chat_completions":
        return ()
    if "gpt-oss" in model_id:
        return _LMH
    if provider == "xai":
        pattern, efforts = _XAI_EFFORTS
        return efforts if pattern.search(model_id) else ()
    if provider == "openrouter":
        if model_id.startswith("anthropic/"):
            return _LMH if _claude_has_effort(model_id) else ()
        return _LMH if any(p.search(model_id) for p in _OPENROUTER_REASONING) else ()
    return ()


def configured_effort(family: str, settings: Settings) -> str | None:
    """The effort the adapter sends when a run asks for none (athena.providers.factory)."""
    if family == "openai_responses":
        return settings.openai_reasoning_effort
    if family == "anthropic":
        return settings.anthropic_effort
    return None


def default_effort(efforts: Sequence[str], configured: str | None = None) -> str | None:
    """The picker's preselected effort: the configured value, else ``medium``, else the middle one."""
    if not efforts:
        return None
    if configured in efforts:
        return configured
    if "medium" in efforts:
        return "medium"
    return efforts[len(efforts) // 2]


def _efficient(model: str) -> bool:
    return any(token in _EFFICIENT for token in _TOKEN_SPLIT.split(model.lower()))


def pick_auto(options: Sequence[Mapping[str, Any]], *, shared_quota_left: bool = True) -> Mapping[str, Any] | None:
    """Auto mode: the most efficient available free model. Small/fast models first, then the server default,
    then list order. Once the caller's daily free runs are used, shared models would be refused, so only
    quota-free ones (Ollama, OpenRouter ``:free`` on the caller's key) count. None when no free model is left."""
    candidates = [(i, o) for i, o in enumerate(options)
                  if o.get("available") and tier(o) == "free" and (shared_quota_left or not o.get("shared"))]
    if not candidates:
        return None
    _, best = min(candidates, key=lambda c: (not _efficient(str(c[1]["model"])), not c[1].get("default"), c[0]))
    return best
