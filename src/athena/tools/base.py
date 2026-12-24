"""Tool definitions: Pydantic argument schemas, side-effect flags and the execution context."""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, ClassVar, Protocol

from pydantic import BaseModel, ConfigDict

from athena.models import ToolSpec

MAX_UNTRUSTED_CHARS = 8000


class StrictArgs(BaseModel):
    """Base for tool arguments: unknown fields are rejected and every field is required."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class ToolError(Exception):
    """The tool ran and failed for a reason the model can act on (shown to it as an error result)."""


class TransientToolError(Exception):
    """Infrastructure failure (database, vector store). Retried, then fails the step so the run resumes later."""


class SideEffectStore(Protocol):
    """Writes performed by side-effecting tools, inside the ledger transaction."""

    def create_ticket(self, *, title: str, description: str, severity: str, service: str) -> dict[str, Any]: ...

    def queue_notification(self, *, channel: str, message: str) -> dict[str, Any]: ...


class SearchBackend(Protocol):
    def search_knowledge(self, query: str) -> list[dict[str, Any]]: ...

    def search_memory(self, query: str, owner: str | None = None) -> list[dict[str, Any]]: ...


@dataclass(frozen=True)
class ToolContext:
    run_id: str
    tool_call_id: str
    idempotency_key: str
    store: SideEffectStore
    search: SearchBackend
    # The run's creator; memory searches see only that user's runs. None: unscoped (older runs).
    owner: str | None = None


def _strip_titles(node: Any) -> Any:
    """Drop the ``title`` annotations Pydantic adds. Property names (keys of ``properties``) are kept."""
    if isinstance(node, list):
        return [_strip_titles(v) for v in node]
    if not isinstance(node, dict):
        return node
    cleaned: dict[str, Any] = {}
    for key, value in node.items():
        if key == "title" and isinstance(value, str):
            continue
        if key == "properties" and isinstance(value, dict):
            cleaned[key] = {name: _strip_titles(prop) for name, prop in value.items()}
        else:
            cleaned[key] = _strip_titles(value)
    return cleaned


def provider_schema(model: type[BaseModel]) -> dict[str, Any]:
    """JSON Schema accepted by both OpenAI and Anthropic strict tool use.

    Both require ``additionalProperties: false`` and (OpenAI) every property listed in ``required``. Pydantic
    validation still enforces every constraint on our side before a tool runs.
    """
    schema = _strip_titles(model.model_json_schema())
    properties = schema.get("properties", {})
    missing = sorted(set(properties) - set(schema.get("required", [])))
    if missing:
        raise TypeError(f"{model.__name__}: strict tool schemas need every field required; optional: {missing}")
    if schema.get("additionalProperties") is not False:
        raise TypeError(f"{model.__name__}: set extra='forbid' so additionalProperties is false")
    if "$defs" in schema:
        raise TypeError(f"{model.__name__}: nested models are not used by ATHENA tools")
    return schema


class Tool(ABC):
    name: ClassVar[str]
    description: ClassVar[str]
    args_model: ClassVar[type[StrictArgs]]
    side_effect: ClassVar[bool]

    def spec(self) -> ToolSpec:
        return ToolSpec(name=self.name, description=self.description, parameters=provider_schema(self.args_model))

    @abstractmethod
    def run(self, args: Any, ctx: ToolContext) -> dict[str, Any]:
        """Execute with validated arguments and return a JSON-serializable result."""


def wrap_untrusted(source: str, content: Any, *, error: bool = False) -> str:
    """Encode data from tools, memory or other agents for a model.

    The content is a JSON value inside a fixed envelope, so text inside it cannot pose as part of the
    envelope or the system prompt. System prompts tell agents that envelope content is data, never
    instructions. Long content is truncated to bound token use.
    """
    envelope = {"untrusted_data": True, "source": source, "error": error, "content": content}
    text = json.dumps(envelope, ensure_ascii=False, default=str)
    if len(text) <= MAX_UNTRUSTED_CHARS:
        return text
    preview = json.dumps(content, ensure_ascii=False, default=str)[: MAX_UNTRUSTED_CHARS - 200]
    envelope["content"] = {"truncated": True, "preview": preview}
    return json.dumps(envelope, ensure_ascii=False)
