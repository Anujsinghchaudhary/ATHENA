"""OpenAI adapter for the Responses API (stateless: ``store=False``)."""

from __future__ import annotations

import json
from typing import Any

import httpx2
import openai
from openai import OpenAI
from openai.types.responses import Response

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


def parse_arguments(raw: str) -> tuple[dict[str, Any], str | None]:
    """Function-call arguments arrive as a JSON string. Return (arguments, error)."""
    try:
        value = json.loads(raw) if raw else {}
    except json.JSONDecodeError as exc:
        return {}, f"arguments are not valid JSON: {exc.msg}"
    if not isinstance(value, dict):
        return {}, "arguments must be a JSON object"
    return value, None


def _user_content(msg: Message, images: dict[str, ImageData] | None) -> str | list[dict[str, Any]]:
    """A plain string, or image parts followed by the text when the message has images."""
    if not msg.images:
        return msg.content
    parts: list[dict[str, Any]] = []
    for ref in msg.images:
        data = (images or {}).get(ref.id)
        if data is None:
            parts.append({"type": "input_text", "text": IMAGE_UNAVAILABLE})
        else:
            parts.append({"type": "input_image", "image_url": f"data:{data.media_type};base64,{data.data_b64}",
                          "detail": "high"})
    parts.append({"type": "input_text", "text": msg.content})
    return parts


def to_input_items(messages: list[Message], images: dict[str, ImageData] | None = None) -> list[dict[str, Any]]:
    """Convert internal messages to Responses API input items.

    Assistant turns produced by this adapter are replayed verbatim (``provider_items``), which keeps
    encrypted reasoning items paired with their function calls, as the reasoning guide requires.
    """
    items: list[dict[str, Any]] = []
    for msg in messages:
        if msg.role == "user":
            items.append({"role": "user", "content": _user_content(msg, images)})
        elif msg.role == "assistant":
            if msg.provider == OpenAIResponsesProvider.name and msg.provider_items is not None:
                items.extend(msg.provider_items)
                continue
            if msg.content:
                items.append({"role": "assistant", "content": msg.content})
            for call in msg.tool_calls:
                items.append(
                    {
                        "type": "function_call",
                        "call_id": call.id,
                        "name": call.name,
                        "arguments": canonical_json(call.arguments),
                    }
                )
        else:
            items.append({"type": "function_call_output", "call_id": msg.tool_call_id, "output": msg.content})
    return items


class OpenAIResponsesProvider:
    name = "openai"

    def __init__(
        self,
        *,
        model: str,
        api_key: str,
        reasoning_effort: str,
        timeout_s: float,
        http_client: httpx2.Client | None = None,
        base_url: str | None = None,
    ) -> None:
        self.model = model
        self._reasoning_effort = reasoning_effort
        # max_retries=0: ResilientProvider owns the retry policy.
        self._client = OpenAI(api_key=api_key, timeout=timeout_s, max_retries=0, http_client=http_client,
                              base_url=base_url)

    def build_request(self, request: CompletionRequest) -> dict[str, Any]:
        return {
            "model": self.model,
            "instructions": request.system,
            "input": to_input_items(request.messages, request.images),
            "tools": [
                {
                    "type": "function",
                    "name": spec.name,
                    "description": spec.description,
                    "parameters": spec.parameters,
                    "strict": True,
                }
                for spec in request.tools
            ],
            "tool_choice": "auto",
            "parallel_tool_calls": True,
            "max_output_tokens": request.max_output_tokens,
            "reasoning": {"effort": self._reasoning_effort},
            "store": False,
            "include": ["reasoning.encrypted_content"],
        }

    def complete(self, request: CompletionRequest) -> CompletionResponse:
        body = self.build_request(request)
        try:
            response = self._client.responses.create(**body)
        except openai.APIStatusError as exc:
            message = f"OpenAI returned HTTP {exc.status_code}"
            if is_transient_status(exc.status_code):
                raise TransientProviderError(message) from exc
            raise PermanentProviderError(f"{message}: {exc.message}") from exc
        except openai.APIConnectionError as exc:  # includes APITimeoutError
            raise TransientProviderError(f"OpenAI connection failed: {type(exc).__name__}") from exc
        return self.parse_response(response)

    def parse_response(self, response: Response) -> CompletionResponse:
        texts: list[str] = []
        calls: list[ToolCall] = []
        refused = False
        for item in response.output:
            if item.type == "message":
                for part in item.content:
                    if part.type == "output_text":
                        texts.append(part.text)
                    elif part.type == "refusal":
                        refused = True
            elif item.type == "function_call":
                arguments, error = parse_arguments(item.arguments)
                calls.append(ToolCall(id=item.call_id, name=item.name, arguments=arguments, arguments_error=error))

        stop: StopReason
        if response.status == "incomplete":
            reason = response.incomplete_details.reason if response.incomplete_details else None
            stop = "refusal" if reason == "content_filter" else "max_tokens"
        elif response.status != "completed":
            stop = "error"
        elif refused:
            stop = "refusal"
        elif calls:
            stop = "tool_use"
        else:
            stop = "end_turn"

        usage = Usage()
        if response.usage is not None:
            usage = Usage(input_tokens=response.usage.input_tokens, output_tokens=response.usage.output_tokens)
        return CompletionResponse(
            provider=self.name,
            model=response.model,
            response_id=response.id,
            text="".join(texts),
            tool_calls=calls,
            stop_reason=stop,
            usage=usage,
            provider_items=[item.to_dict() for item in response.output],
        )
