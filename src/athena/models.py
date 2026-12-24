"""Provider-neutral internal schema shared by agents, graph nodes and provider adapters."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

AgentName = Literal["supervisor", "researcher", "operator"]
SpecialistName = Literal["researcher", "operator"]
StopReason = Literal["end_turn", "tool_use", "max_tokens", "refusal", "error"]
EscalationKind = Literal["tool_approval", "step_limit", "invalid_tool_calls"]
# Stands in for an attached image whose data the request does not carry (deleted, or not loaded).
IMAGE_UNAVAILABLE = "[image no longer available]"


def canonical_json(value: Any) -> str:
    """Stable JSON used for comparisons and hashing (sorted keys, no whitespace)."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def utcnow_iso() -> str:
    return datetime.now(UTC).isoformat()


class ToolCall(BaseModel):
    """A tool call requested by a model, normalized across providers."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    # Set when the provider returned arguments that are not a JSON object.
    arguments_error: str | None = None

    def signature(self) -> tuple[str, str]:
        """(name, canonical arguments): what parity and approval binding compare."""
        return self.name, canonical_json(self.arguments)


class ImageRef(BaseModel):
    """An image attached to a user message (athena.repository.image_ref). Graph state stores only this reference;
    the bytes stay in the attachments table and are loaded for each LLM call."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    id: str
    media_type: str
    width: int = 0
    height: int = 0
    filename: str = ""


class ImageData(BaseModel):
    """An image's bytes for one LLM request, base64 encoded. Never stored in state, checkpoints or the audit log."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    media_type: str
    data_b64: str


class Message(BaseModel):
    """One conversation entry.

    ``provider_items`` holds the provider's raw output (OpenAI output items, Anthropic content blocks) so the
    same adapter can replay it unchanged, which both APIs require for reasoning/thinking continuity. Agents
    never read it. ``images`` (user messages only) are references; the request carries their data.
    """

    model_config = ConfigDict(extra="forbid")

    role: Literal["user", "assistant", "tool"]
    content: str = ""
    images: list[ImageRef] | None = None
    tool_calls: list[ToolCall] = Field(default_factory=list)
    tool_call_id: str | None = None
    tool_name: str | None = None
    is_error: bool = False
    provider: str | None = None
    provider_items: list[dict[str, Any]] | None = None


class ToolSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    description: str
    parameters: dict[str, Any]


class CompletionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent: AgentName
    system: str
    messages: list[Message]
    tools: list[ToolSpec]
    max_output_tokens: int
    # Data for the image references in ``messages``, by id (athena.graph.vision.prepare_images).
    images: dict[str, ImageData] = Field(default_factory=dict)


class Usage(BaseModel):
    input_tokens: int = 0
    output_tokens: int = 0


class CompletionResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: str
    model: str
    response_id: str | None = None
    text: str = ""
    tool_calls: list[ToolCall] = Field(default_factory=list)
    stop_reason: StopReason
    usage: Usage = Field(default_factory=Usage)
    provider_items: list[dict[str, Any]] = Field(default_factory=list)

    def to_message(self) -> Message:
        return Message(
            role="assistant",
            content=self.text,
            tool_calls=list(self.tool_calls),
            provider=self.provider,
            provider_items=self.provider_items or None,
        )


class Escalation(BaseModel):
    """Payload passed to ``interrupt()`` and shown to reviewers."""

    model_config = ConfigDict(extra="forbid")

    id: str
    kind: EscalationKind
    reason: str
    agent: AgentName
    tool_calls: list[ToolCall] = Field(default_factory=list)
    context: dict[str, Any] = Field(default_factory=dict)
    created_at: str = Field(default_factory=utcnow_iso)


class ReviewDecision(BaseModel):
    """Resume value for ``Command(resume=...)``. Validated by ``interrupt(response_schema=...)``."""

    model_config = ConfigDict(extra="forbid")

    escalation_id: str = Field(min_length=1, max_length=100)
    decision: Literal["approve", "reject"]
    reviewer: str = Field(min_length=1, max_length=100)
    comment: str = Field(default="", max_length=2000)
