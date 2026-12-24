"""Recorded LLM responses (vcrpy) for deterministic runs without API keys.

Requests are matched on their *conversation structure*: the agent (first line of the system prompt), every
user text, and the name and arguments of every tool call made so far. Tool results and assistant text are
ignored because tool results carry run-specific values (ticket numbers, search scores) that change between
runs, while the structure is fixed by the recorded responses themselves. The same matcher works after a
crash: a resumed worker asks for the next step and gets it, regardless of how many requests the previous
process made.
"""

from __future__ import annotations

import base64
import binascii
import copy
import hashlib
import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import vcr
from vcr.errors import CannotOverwriteExistingCassetteException
from vcr.matchers import read_body
from vcr.patch import PATCHER_NAMES

from athena.models import CompletionRequest, CompletionResponse, canonical_json
from athena.providers.base import LLMProvider, PermanentProviderError

LLM_HOSTS = frozenset({"api.openai.com", "api.anthropic.com"})
MATCHER_NAME = "athena_conversation"
_FILTERED_HEADERS = [
    "authorization",
    "x-api-key",
    "openai-organization",
    "openai-project",
    "cookie",
    "set-cookie",
    "anthropic-organization-id",
    "openai-organization-id",
]


def _first_line(text: str) -> str:
    return text.strip().splitlines()[0] if text.strip() else ""


def _openai_key(body: dict[str, Any]) -> dict[str, Any]:
    user_texts: list[str] = []
    calls: list[list[str]] = []
    for item in body.get("input") or []:
        if item.get("role") == "user" and item.get("type", "message") == "message":
            content = item.get("content")
            if isinstance(content, str):
                user_texts.append(content)
            else:
                user_texts.extend(part.get("text", "") for part in content or [] if part.get("type") == "input_text")
        elif item.get("type") == "function_call":
            try:
                arguments = json.loads(item.get("arguments") or "{}")
            except json.JSONDecodeError:
                arguments = item.get("arguments")
            calls.append([item.get("name", ""), canonical_json(arguments)])
    return {"agent": _first_line(body.get("instructions") or ""), "user": user_texts, "calls": calls}


def _anthropic_key(body: dict[str, Any]) -> dict[str, Any]:
    system = body.get("system") or ""
    if isinstance(system, list):
        system = "\n".join(block.get("text", "") for block in system)
    user_texts: list[str] = []
    calls: list[list[str]] = []
    for turn in body.get("messages") or []:
        content = turn.get("content")
        blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content or []
        for block in blocks:
            if turn.get("role") == "user" and block.get("type") == "text":
                user_texts.append(block.get("text", ""))
            elif turn.get("role") == "assistant" and block.get("type") == "tool_use":
                calls.append([block.get("name", ""), canonical_json(block.get("input"))])
    return {"agent": _first_line(system), "user": user_texts, "calls": calls}


def conversation_key(path: str, body: dict[str, Any]) -> dict[str, Any]:
    if path.endswith("/responses"):
        return {"api": "openai.responses", **_openai_key(body)}
    if path.endswith("/messages"):
        return {"api": "anthropic.messages", **_anthropic_key(body)}
    return {"api": path, "body": canonical_json(body)}


def request_key(request: Any) -> dict[str, Any]:
    raw = read_body(request)
    try:
        body = json.loads(raw) if raw else {}
    except (ValueError, TypeError):
        body = {"raw": raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)}
    return conversation_key(urlsplit(request.uri).path, body)


def conversation_matcher(r1: Any, r2: Any) -> None:
    k1, k2 = request_key(r1), request_key(r2)
    if k1 != k2:
        raise AssertionError(f"conversation differs: {canonical_json(k1)} != {canonical_json(k2)}")


def _only_llm_hosts(request: Any) -> Any:
    """Returning None tells vcrpy to let the request through (Chroma, OTLP exporter, ...)."""
    return request if urlsplit(request.uri).hostname in LLM_HOSTS else None


_DATA_URL = re.compile(r"^data:(image/[a-z0-9.+-]+);base64,(.*)$", re.DOTALL)


def _digest(data_b64: str) -> str:
    try:
        raw = base64.b64decode(data_b64, validate=True)
    except (binascii.Error, ValueError):
        raw = data_b64.encode("utf-8", "replace")
    return f"sha256:{hashlib.sha256(raw).hexdigest()}"


def scrub_images(value: Any) -> Any:
    """A copy of a request body with every image's base64 data replaced by the SHA-256 of its bytes.

    Covers OpenAI ``input_image`` and Chat Completions ``image_url`` data URLs and Anthropic base64 image sources,
    so cassettes never store attached images (screenshots can hold private data) and stay small.
    """
    if isinstance(value, dict):
        if value.get("type") == "base64" and isinstance(value.get("data"), str):
            return {**value, "data": _digest(value["data"])}
        return {key: scrub_images(item) for key, item in value.items()}
    if isinstance(value, list):
        return [scrub_images(item) for item in value]
    if isinstance(value, str) and value.startswith("data:image/"):
        found = _DATA_URL.match(value)
        if found:
            return f"data:{found.group(1)};{_digest(found.group(2))}"
    return value


def _before_record(request: Any) -> Any:
    request = _only_llm_hosts(request)
    if request is None:
        return None
    raw = read_body(request)
    if not raw or b"base64" not in (raw if isinstance(raw, bytes) else raw.encode()):
        return request
    try:
        body = json.loads(raw)
    except (ValueError, TypeError):
        return request
    scrubbed = copy.deepcopy(request)
    scrubbed.body = json.dumps(scrub_images(body)).encode()
    return scrubbed


def build_vcr(cassette_dir: Path) -> vcr.VCR:
    instance = vcr.VCR(
        cassette_library_dir=str(cassette_dir),
        serializer="yaml",
        match_on=["method", "scheme", "host", "port", "path", MATCHER_NAME],
        filter_headers=_FILTERED_HEADERS,
        before_record_request=_before_record,
        decode_compressed_response=True,
        # The provider SDKs use httpx2 only. Leaving every other HTTP library unpatched keeps the OTLP span
        # exporter (requests/urllib3, background thread) and the Chroma client (httpx) out of the cassette.
        skip_patchers=[name for name in PATCHER_NAMES if name != "httpx2"],
    )
    instance.register_matcher(MATCHER_NAME, conversation_matcher)
    return instance


def _missing_interaction(exc: BaseException) -> bool:
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        if isinstance(current, CannotOverwriteExistingCassetteException):
            return True
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return False


class ReplayingProvider:
    """Runs each call inside a vcrpy cassette. The cassette is opened in the calling thread (vcrpy 10 rule)."""

    def __init__(self, inner: LLMProvider, *, cassette_dir: Path, record: bool) -> None:
        self.inner = inner
        self.name = inner.name
        self.model = inner.model
        self._vcr = build_vcr(cassette_dir)
        self._cassette = f"{inner.name}.yaml"
        self._record_mode = "new_episodes" if record else "none"

    def complete(self, request: CompletionRequest) -> CompletionResponse:
        # allow_playback_repeats: concurrent runs and resumed runs ask for the same recorded step.
        with self._vcr.use_cassette(self._cassette, record_mode=self._record_mode, allow_playback_repeats=True):
            try:
                return self.inner.complete(request)
            except Exception as exc:  # vcrpy's error may arrive raw or wrapped by the SDK
                if _missing_interaction(exc):
                    raise PermanentProviderError(
                        f"LLM replay: no recorded {self.name} interaction matches this request "
                        f"(agent={request.agent}). ATHENA_LLM_MODE=replay only serves the recorded scenarios."
                    ) from exc
                raise
