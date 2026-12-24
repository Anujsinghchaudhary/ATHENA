"""Anthropic adapter for the Messages API with client tools (``tool_use`` / ``tool_result`` blocks)."""

from __future__ import annotations

from typing import Any

import anthropic
import httpx2
from anthropic import Anthropic
from anthropic.types import Message as AnthropicMessage

from athena.models import (
    IMAGE_UNAVAILABLE,
    CompletionRequest,
    CompletionResponse,
    ImageData,
    Message,
    StopReason,
    ToolCall,
    Usage,
)
from athena.providers.base import (
    PermanentProviderError,
    TransientProviderError,
    is_transient_status,
)

_STOP_REASONS: dict[str, StopReason] = {
    "tool_use": "tool_use",
    "end_turn": "end_turn",
    "stop_sequence": "end_turn",
    "max_tokens": "max_tokens",
    "model_context_window_exceeded": "max_tokens",
    "refusal": "refusal",
    # pause_turn only happens with server tools, which ATHENA does not use. schema_enforcement_failed means
    # "discard the response and do not run its tool calls". Both count as an invalid turn.
    "pause_turn": "error",
    "schema_enforcement_failed": "error",
}


def _user_blocks(msg: Message, images: dict[str, ImageData] | None) -> list[dict[str, Any]]:
    """Image blocks first, then the text (Anthropic recommends images before the question about them)."""
    blocks: list[dict[str, Any]] = []
    for ref in msg.images or []:
        data = (images or {}).get(ref.id)
        if data is None:
            blocks.append({"type": "text", "text": IMAGE_UNAVAILABLE})
        else:
            blocks.append({"type": "image",
                           "source": {"type": "base64", "media_type": data.media_type, "data": data.data_b64}})
    blocks.append({"type": "text", "text": msg.content})
    return blocks


def to_messages(messages: list[Message], images: dict[str, ImageData] | None = None) -> list[dict[str, Any]]:
    """Convert internal messages to Messages API turns.

    * Consecutive tool results become one user turn with one ``tool_result`` block per call.
    * ``tool_result`` blocks come before any text or image in a user turn, as the API requires.
    * Assistant turns produced by this adapter are replayed unchanged (thinking blocks keep their signatures).
    """
    turns: list[dict[str, Any]] = []

    def push(role: str, blocks: list[dict[str, Any]]) -> None:
        if turns and turns[-1]["role"] == role:
            turns[-1]["content"].extend(blocks)
        else:
            turns.append({"role": role, "content": list(blocks)})

    for msg in messages:
        if msg.role == "user":
            push("user", _user_blocks(msg, images))
        elif msg.role == "assistant":
            if msg.provider == AnthropicMessagesProvider.name and msg.provider_items is not None:
                push("assistant", [dict(block) for block in msg.provider_items])
                continue
            blocks: list[dict[str, Any]] = []
            if msg.content:
                blocks.append({"type": "text", "text": msg.content})
            blocks.extend(
                {"type": "tool_use", "id": call.id, "name": call.name, "input": call.arguments}
                for call in msg.tool_calls
            )
            push("assistant", blocks)
        else:
            block: dict[str, Any] = {"type": "tool_result", "tool_use_id": msg.tool_call_id, "content": msg.content}
            if msg.is_error:
                block["is_error"] = True
            push("user", [block])

    for turn in turns:
        if turn["role"] == "user":
            turn["content"].sort(key=lambda b: 0 if b.get("type") == "tool_result" else 1)
    return turns


class AnthropicMessagesProvider:
    name = "anthropic"

    def __init__(
        self,
        *,
        model: str,
        api_key: str,
        effort: str,
        timeout_s: float,
        http_client: httpx2.Client | None = None,
        base_url: str | None = None,
    ) -> None:
        self.model = model
        self._effort = effort
        # max_retries=0: ResilientProvider owns the retry policy.
        self._client = Anthropic(api_key=api_key, timeout=timeout_s, max_retries=0, http_client=http_client,
                                 base_url=base_url)

    def build_request(self, request: CompletionRequest) -> dict[str, Any]:
        return {
            "model": self.model,
            "max_tokens": request.max_output_tokens,
            "system": request.system,
            "messages": to_messages(request.messages, request.images),
            "tools": [
                {
                    "name": spec.name,
                    "description": spec.description,
                    "input_schema": spec.parameters,
                    "strict": True,
                }
                for spec in request.tools
            ],
            "tool_choice": {"type": "auto"},
            "thinking": {"type": "adaptive"},
            "output_config": {"effort": self._effort},
        }

    def complete(self, request: CompletionRequest) -> CompletionResponse:
        body = self.build_request(request)
        try:
            message = self._client.messages.create(**body)
        except anthropic.APIStatusError as exc:
            text = f"Anthropic returned HTTP {exc.status_code}"
            if is_transient_status(exc.status_code):
                raise TransientProviderError(text) from exc
            raise PermanentProviderError(f"{text}: {exc.message}") from exc
        except anthropic.APIConnectionError as exc:  # includes APITimeoutError
            raise TransientProviderError(f"Anthropic connection failed: {type(exc).__name__}") from exc
        return self.parse_response(message)

    def parse_response(self, message: AnthropicMessage) -> CompletionResponse:
        texts: list[str] = []
        calls: list[ToolCall] = []
        for block in message.content:
            if block.type == "text":
                texts.append(block.text)
            elif block.type == "tool_use":
                if isinstance(block.input, dict):
                    calls.append(ToolCall(id=block.id, name=block.name, arguments=dict(block.input)))
                else:
                    calls.append(
                        ToolCall(id=block.id, name=block.name, arguments_error="tool input must be a JSON object")
                    )
        stop = _STOP_REASONS.get(message.stop_reason or "", "error")
        return CompletionResponse(
            provider=self.name,
            model=message.model,
            response_id=message.id,
            text="".join(texts),
            tool_calls=calls,
            stop_reason=stop,
            usage=Usage(input_tokens=message.usage.input_tokens, output_tokens=message.usage.output_tokens),
            provider_items=[block.to_dict() for block in message.content],
        )
