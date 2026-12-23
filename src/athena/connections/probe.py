"""Verify a provider connection: check the key and list the models it can use.

Verification always calls the real provider (it is a connection test), whatever ATHENA_LLM_MODE says. Errors are
reported as short, fixed messages plus the provider's HTTP status; response bodies are never echoed back, so the
endpoint cannot be used to read arbitrary pages.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

import httpx2

from athena.connections.catalog import ProviderPreset
from athena.connections.urls import UnsafeUrl, normalize

ANTHROPIC_VERSION = "2023-06-01"
MAX_MODELS = 300
# What a model id may look like. Anything else is dropped, so ids stay safe to show in labels.
MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@+\-]{0,199}")
# OpenAI's list includes embedding, audio, image and moderation models, which cannot run agents.
_OPENAI_NON_CHAT = re.compile(
    r"embedding|tts|whisper|dall-e|davinci|babbage|moderation|transcribe|realtime|audio|image|search|sora|speech"
)


@dataclass
class ProbeResult:
    ok: bool
    message: str
    models: list[str] = field(default_factory=list)
    status_code: int | None = None


def _headers(preset: ProviderPreset, api_key: str) -> dict[str, str]:
    if preset.family == "anthropic":
        return {"x-api-key": api_key, "anthropic-version": ANTHROPIC_VERSION} if api_key else {}
    return {"Authorization": f"Bearer {api_key}"} if api_key else {}


def _failure(response: httpx2.Response, what: str) -> ProbeResult:
    code = response.status_code
    if code in (401, 403):
        message = "The provider rejected the API key."
    elif code == 404:
        message = f"The provider has no {what} endpoint at this URL. Check the base URL."
    elif code == 429:
        message = "The provider is rate-limiting this key. Try again in a minute."
    elif code >= 500:
        message = f"The provider had an error (HTTP {code}). Try again later."
    else:
        message = f"The provider refused the request (HTTP {code})."
    return ProbeResult(ok=False, message=message, status_code=code)


def _model_ids(payload: Any, preset: ProviderPreset) -> list[str]:
    items = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return []
    ids: list[str] = []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            continue
        model_id = item["id"]
        if not MODEL_ID.fullmatch(model_id):
            continue
        if preset.family == "openai_responses" and _OPENAI_NON_CHAT.search(model_id):
            continue
        params = item.get("supported_parameters")
        if isinstance(params, list) and "tools" not in params:  # OpenRouter reports tool support per model
            continue
        ids.append(model_id)
    return sorted(set(ids))[:MAX_MODELS]


def probe(
    preset: ProviderPreset, base_url: str, api_key: str, *, timeout_s: float,
    transport: httpx2.BaseTransport | None = None,
) -> ProbeResult:
    if preset.key_required and not api_key:
        return ProbeResult(ok=False, message="Enter an API key.")
    try:
        url = normalize(base_url or preset.base_url)
    except UnsafeUrl as exc:
        return ProbeResult(ok=False, message=str(exc))
    models_url = f"{url}/v1/models" if preset.family == "anthropic" else f"{url}/models"
    headers = {"Accept": "application/json", **_headers(preset, api_key)}
    try:
        with httpx2.Client(timeout=timeout_s, follow_redirects=False, transport=transport) as client:
            if preset.auth_check_path:
                check = client.get(f"{url}{preset.auth_check_path}", headers=headers)
                if check.status_code >= 400:
                    return _failure(check, "key check")
            response = client.get(models_url, headers=headers, params={"limit": 1000} if preset.family == "anthropic" else None)
            if response.is_redirect:
                return ProbeResult(ok=False, message="The provider redirected the request. Use the final URL.",
                                   status_code=response.status_code)
            if response.status_code >= 400:
                return _failure(response, "models")
            payload = response.json()
    except httpx2.TimeoutException:
        return ProbeResult(ok=False, message=f"No answer within {timeout_s:.0f} s. Check the URL and that the server runs.")
    except httpx2.HTTPError as exc:
        return ProbeResult(ok=False, message=f"Cannot reach the provider ({type(exc).__name__}). Check the URL.")
    except ValueError:
        return ProbeResult(ok=False, message="The provider's reply is not JSON. Check the base URL.")
    models = _model_ids(payload, preset)
    if not models:
        return ProbeResult(ok=True, message="Connected, but the provider lists no usable models.", models=[],
                           status_code=response.status_code)
    noun = "agent" if preset.family == "kiro_crew" else "model"
    return ProbeResult(ok=True, message=f"Connected · {len(models)} {noun}{'s' if len(models) != 1 else ''}",
                       models=models, status_code=response.status_code)
