"""Adapter for OpenAI-compatible Chat Completions APIs with tool calling (OpenRouter, Groq, Mistral, Ollama, ...)."""

from __future__ import annotations

from typing import Any

import httpx2
import openai
from openai import OpenAI
from openai.types.chat import ChatCompletion

from athena.models import (
    IMAGE_UNAVAILABLE,
    CompletionRequest,
    CompletionResponse,
    ImageData,
    Message,
    StopReason,
    ToolCall,
    Usage,
    canonical_json,
)
from athena.providers.base import (
    PermanentProviderError,
    TransientProviderError,
    is_transient_status,
)
from athena.providers.openai_provider import parse_arguments

_FINISH: dict[str, StopReason] = {
    "tool_calls": "tool_use",
    "function_call": "tool_use",
    "stop": "end_turn",
    "length": "max_tokens",
    "content_filter": "refusal",
}


def _user_content(msg: Message, images: dict[str, ImageData] | None) -> str | list[dict[str, Any]]:
    if not msg.images:
        return msg.content
    parts: list[dict[str, Any]] = []
    for ref in msg.images:
        data = (images or {}).get(ref.id)
        if data is None:
            parts.append({"type": "text", "text": IMAGE_UNAVAILABLE})
        else:
            parts.append({"type": "image_url", "image_url": {"url": f"data:{data.media_type};base64,{data.data_b64}"}})
    parts.append({"type": "text", "text": msg.content})
    return parts


def to_chat_messages(system: str, messages: list[Message],
                     images: dict[str, ImageData] | None = None) -> list[dict[str, Any]]:
    """Internal messages -> Chat Completions messages. Each tool result answers its call by ``tool_call_id``."""
    out: list[dict[str, Any]] = [{"role": "system", "content": system}]
    for msg in messages:
        if msg.role == "user":
            out.append({"role": "user", "content": _user_content(msg, images)})
        elif msg.role == "assistant":
            entry: dict[str, Any] = {"role": "assistant", "content": msg.content or None}
            if msg.tool_calls:
                entry["tool_calls"] = [
                    {"id": call.id, "type": "function",
                     "function": {"name": call.name, "arguments": canonical_json(call.arguments)}}
                    for call in msg.tool_calls
                ]
            out.append(entry)
        else:
            out.append({"role": "tool", "tool_call_id": msg.tool_call_id, "content": msg.content})
    return out


class ChatCompletionsProvider:
    def __init__(
        self,
        *,
        name: str,
        model: str,
        base_url: str,
        api_key: str,
        timeout_s: float,
        http_client: httpx2.Client | None = None,
        reasoning_effort: str | None = None,
    ) -> None:
        self.name = name
        self.model = model
        self._reasoning_effort = reasoning_effort
        # Local servers ignore the key, but the SDK requires one.
        self._client = OpenAI(api_key=api_key or "not-needed", base_url=base_url, timeout=timeout_s, max_retries=0,
                              http_client=http_client)

    def build_request(self, request: CompletionRequest) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": self.model,
            "messages": to_chat_messages(request.system, request.messages, request.images),
            "tools": [
                {"type": "function",
                 "function": {"name": spec.name, "description": spec.description, "parameters": spec.parameters}}
                for spec in request.tools
            ],
            "tool_choice": "auto",
            "max_tokens": request.max_output_tokens,
        }
        if self._reasoning_effort is not None:
            # OpenRouter takes a unified reasoning object; Groq, xAI, Ollama and others take the OpenAI field.
            if self.name == "openrouter":
                body["extra_body"] = {"reasoning": {"effort": self._reasoning_effort}}
            else:
                body["reasoning_effort"] = self._reasoning_effort
        return body

    def complete(self, request: CompletionRequest) -> CompletionResponse:
        body = self.build_request(request)
        try:
            completion = self._client.chat.completions.create(**body)
        except openai.APIStatusError as exc:
            text = f"{self.name} returned HTTP {exc.status_code}"
            if is_transient_status(exc.status_code):
                raise TransientProviderError(text) from exc
            raise PermanentProviderError(f"{text}: {exc.message}"[:500]) from exc
        except openai.APIConnectionError as exc:
            raise TransientProviderError(f"{self.name} connection failed: {type(exc).__name__}") from exc
        return self.parse_response(completion)

    def parse_response(self, completion: ChatCompletion) -> CompletionResponse:
        if not completion.choices:
            return CompletionResponse(provider=self.name, model=completion.model or self.model,
                                      response_id=completion.id, stop_reason="error")
        choice = completion.choices[0]
        message = choice.message
        calls: list[ToolCall] = []
        for call in message.tool_calls or []:
            function = getattr(call, "function", None)
            if function is None:  # custom (non-function) tool calls are not used by ATHENA
                continue
            arguments, error = parse_arguments(function.arguments or "")
            calls.append(ToolCall(id=call.id, name=function.name, arguments=arguments, arguments_error=error))
        stop = _FINISH.get(choice.finish_reason or "", "error")
        if calls and stop == "end_turn":
            stop = "tool_use"  # some servers report "stop" alongside tool calls
        elif not calls and stop == "tool_use":
            stop = "error"  # "tool_calls" with nothing to run: an invalid turn, not a silent no-op
        usage = Usage()
        if completion.usage is not None:
            usage = Usage(input_tokens=completion.usage.prompt_tokens or 0,
                          output_tokens=completion.usage.completion_tokens or 0)
        return CompletionResponse(
            provider=self.name,
            model=completion.model or self.model,
            response_id=completion.id,
            text=message.content or "",
            tool_calls=calls,
            stop_reason=stop,
            usage=usage,
        )
