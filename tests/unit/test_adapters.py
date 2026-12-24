"""Provider adapters: request formats, response normalization and error classification."""

from __future__ import annotations

import json

import httpx2
import pytest
from anthropic.types import Message as AnthropicMessage
from openai.types.responses import Response

from athena.config import Settings
from athena.models import CompletionRequest, Message, ToolCall, ToolSpec
from athena.providers import PermanentProviderError, TransientProviderError
from athena.providers.anthropic_provider import AnthropicMessagesProvider, to_messages
from athena.providers.chat_completions import ChatCompletionsProvider
from athena.providers.factory import build_connection_provider, build_provider
from athena.providers.openai_provider import OpenAIResponsesProvider, to_input_items

SPEC = ToolSpec(
    name="search_knowledge_base",
    description="Search.",
    parameters={"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"],
                "additionalProperties": False},
)
CALL = ToolCall(id="call_1", name="search_knowledge_base", arguments={"query": "checkout"})
CONVERSATION = [
    Message(role="user", content="Find the runbook."),
    # produced by another provider: no provider_items, so it is rebuilt from the normalized fields
    Message(role="assistant", content="Searching.", tool_calls=[CALL, CALL.model_copy(update={"id": "call_2"})],
            provider="other"),
    Message(role="tool", tool_call_id="call_1", tool_name="search_knowledge_base", content='{"r": 1}'),
    Message(role="tool", tool_call_id="call_2", tool_name="search_knowledge_base", content="boom", is_error=True),
    Message(role="user", content="Continue."),
]


def _request() -> CompletionRequest:
    return CompletionRequest(agent="researcher", system="ATHENA researcher agent.", messages=CONVERSATION,
                             tools=[SPEC], max_output_tokens=1000)


def _openai(handler=None) -> OpenAIResponsesProvider:
    client = httpx2.Client(transport=httpx2.MockTransport(handler)) if handler else None
    return OpenAIResponsesProvider(model="gpt-6.2-sol", api_key="k", reasoning_effort="medium", timeout_s=5,
                                   http_client=client)


def _anthropic(handler=None) -> AnthropicMessagesProvider:
    client = httpx2.Client(transport=httpx2.MockTransport(handler)) if handler else None
    return AnthropicMessagesProvider(model="claude-sonnet-5-6", api_key="k", effort="medium", timeout_s=5,
                                     http_client=client)


def test_openai_request_uses_stateless_responses_api_with_strict_tools():
    body = _openai().build_request(_request())
    assert body["store"] is False
    assert body["include"] == ["reasoning.encrypted_content"]
    assert body["instructions"] == "ATHENA researcher agent."
    assert body["tools"] == [{"type": "function", "name": "search_knowledge_base", "description": "Search.",
                              "parameters": SPEC.parameters, "strict": True}]
    assert to_input_items(CONVERSATION) == [
        {"role": "user", "content": "Find the runbook."},
        {"role": "assistant", "content": "Searching."},
        {"type": "function_call", "call_id": "call_1", "name": "search_knowledge_base", "arguments": '{"query":"checkout"}'},
        {"type": "function_call", "call_id": "call_2", "name": "search_knowledge_base", "arguments": '{"query":"checkout"}'},
        {"type": "function_call_output", "call_id": "call_1", "output": '{"r": 1}'},
        {"type": "function_call_output", "call_id": "call_2", "output": "boom"},
        {"role": "user", "content": "Continue."},
    ]


def test_openai_replays_its_own_items_verbatim():
    items = [{"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "x"},
             {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "n", "arguments": "{}"}]
    message = Message(role="assistant", tool_calls=[CALL], provider="openai", provider_items=items)
    assert to_input_items([message]) == items


def _openai_response(output, status="completed", incomplete=None) -> Response:
    return Response.model_validate({
        "id": "resp_1", "object": "response", "created_at": 1, "status": status, "error": None,
        "incomplete_details": incomplete, "instructions": None, "max_output_tokens": None, "model": "gpt-6.2-sol",
        "output": output, "parallel_tool_calls": True, "previous_response_id": None, "store": False,
        "temperature": 1.0, "text": {"format": {"type": "text"}}, "tool_choice": "auto", "tools": [], "top_p": 1.0,
        "truncation": "disabled", "metadata": {},
        "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15,
                  "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
                  "output_tokens_details": {"reasoning_tokens": 0}},
    })


def test_openai_parses_function_calls_and_flags_bad_json():
    response = _openai().parse_response(_openai_response([
        {"type": "function_call", "id": "fc_1", "call_id": "call_a", "name": "search_knowledge_base",
         "arguments": '{"query": "x"}', "status": "completed"},
        {"type": "function_call", "id": "fc_2", "call_id": "call_b", "name": "search_memory",
         "arguments": '{"query": ', "status": "completed"},
    ]))
    assert response.stop_reason == "tool_use"
    assert response.tool_calls[0] == ToolCall(id="call_a", name="search_knowledge_base", arguments={"query": "x"})
    assert response.tool_calls[1].arguments_error.startswith("arguments are not valid JSON")
    assert response.usage.input_tokens == 10


def test_openai_incomplete_response_is_not_a_tool_turn():
    response = _openai().parse_response(_openai_response(
        [{"type": "function_call", "id": "fc_1", "call_id": "c", "name": "n", "arguments": '{"a"', "status": "incomplete"}],
        status="incomplete", incomplete={"reason": "max_output_tokens"},
    ))
    assert response.stop_reason == "max_tokens"


def test_anthropic_request_merges_tool_results_into_one_user_turn():
    body = _anthropic().build_request(_request())
    assert body["system"] == "ATHENA researcher agent."
    assert body["tools"] == [{"name": "search_knowledge_base", "description": "Search.",
                              "input_schema": SPEC.parameters, "strict": True}]
    assert body["thinking"] == {"type": "adaptive"}
    messages = to_messages(CONVERSATION)
    assert [m["role"] for m in messages] == ["user", "assistant", "user"]
    assert messages[1]["content"] == [
        {"type": "text", "text": "Searching."},
        {"type": "tool_use", "id": "call_1", "name": "search_knowledge_base", "input": {"query": "checkout"}},
        {"type": "tool_use", "id": "call_2", "name": "search_knowledge_base", "input": {"query": "checkout"}},
    ]
    # tool_result blocks first, one per tool_use, then the follow-up text
    assert messages[2]["content"] == [
        {"type": "tool_result", "tool_use_id": "call_1", "content": '{"r": 1}'},
        {"type": "tool_result", "tool_use_id": "call_2", "content": "boom", "is_error": True},
        {"type": "text", "text": "Continue."},
    ]


def _anthropic_message(content, stop_reason) -> AnthropicMessage:
    return AnthropicMessage.model_validate({
        "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-sonnet-5-6", "content": content,
        "stop_reason": stop_reason, "stop_sequence": None, "usage": {"input_tokens": 7, "output_tokens": 3},
    })


@pytest.mark.parametrize(
    ("stop_reason", "expected"),
    [("tool_use", "tool_use"), ("end_turn", "end_turn"), ("max_tokens", "max_tokens"), ("refusal", "refusal"),
     ("schema_enforcement_failed", "error"), ("pause_turn", "error"), ("model_context_window_exceeded", "max_tokens")],
)
def test_anthropic_stop_reasons(stop_reason, expected):
    content = [{"type": "thinking", "thinking": "t", "signature": "s"},
               {"type": "tool_use", "id": "toolu_1", "name": "search_memory", "input": {"query": "x"}}]
    response = _anthropic().parse_response(_anthropic_message(content, stop_reason))
    assert response.stop_reason == expected
    assert response.tool_calls == [ToolCall(id="toolu_1", name="search_memory", arguments={"query": "x"})]
    assert response.provider_items[0] == {"type": "thinking", "thinking": "t", "signature": "s"}


def _status_handler(status_code):
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(status_code, json={"error": {"type": "x", "message": "nope"}})
    return handler


@pytest.mark.parametrize("make", [_openai, _anthropic])
@pytest.mark.parametrize(("status_code", "error"), [(429, TransientProviderError), (503, TransientProviderError),
                                                     (408, TransientProviderError), (400, PermanentProviderError),
                                                     (401, PermanentProviderError)])
def test_http_errors_are_classified(make, status_code, error):
    with pytest.raises(error):
        make(_status_handler(status_code)).complete(_request())


@pytest.mark.parametrize("make", [_openai, _anthropic])
def test_connection_errors_are_transient(make):
    def handler(request):
        raise httpx2.ConnectError("refused", request=request)

    with pytest.raises(TransientProviderError):
        make(handler).complete(_request())


def test_messages_round_trip_through_json():
    dumped = [json.loads(m.model_dump_json()) for m in CONVERSATION]
    assert [Message.model_validate(d) for d in dumped] == CONVERSATION


# Per-run reasoning effort ---------------------------------------------------------------------------------
def _chat(name: str, effort: str | None = None) -> ChatCompletionsProvider:
    return ChatCompletionsProvider(name=name, model="m", base_url="https://8.8.8.8/v1", api_key="k", timeout_s=5,
                                   reasoning_effort=effort)


def test_chat_completions_sends_reasoning_effort_only_when_set():
    plain = _chat("groq").build_request(_request())
    assert "reasoning_effort" not in plain and "extra_body" not in plain
    assert _chat("groq", "high").build_request(_request())["reasoning_effort"] == "high"
    routed = _chat("openrouter", "low").build_request(_request())
    assert routed["extra_body"] == {"reasoning": {"effort": "low"}} and "reasoning_effort" not in routed


def _adapter(provider):
    while hasattr(provider, "inner"):  # ResilientProvider -> ReplayingProvider -> adapter
        provider = provider.inner
    return provider


def test_server_providers_take_a_per_run_effort_over_the_setting():
    settings = Settings(llm_mode="replay", openai_reasoning_effort="medium", anthropic_effort="medium")
    assert _adapter(build_provider("openai", settings)).build_request(_request())["reasoning"] == {"effort": "medium"}
    openai = _adapter(build_provider("openai", settings, reasoning_effort="xhigh"))
    assert openai.build_request(_request())["reasoning"] == {"effort": "xhigh"}
    anthropic = _adapter(build_provider("anthropic", settings, reasoning_effort="max"))
    assert anthropic.build_request(_request())["output_config"] == {"effort": "max"}


@pytest.mark.parametrize(
    ("preset", "model", "field", "expected"),
    [("openai", "o4-mini", "reasoning", {"effort": "high"}),
     ("anthropic", "claude-sonnet-4-6", "output_config", {"effort": "high"}),
     ("groq", "openai/gpt-oss-20b", "reasoning_effort", "high")],
)
def test_connection_providers_take_a_per_run_effort(preset, model, field, expected):
    connection = {"id": "5b2f0d8e-1c2b-4d4e-9f00-123456789abc", "preset": preset, "name": preset,
                  "base_url": "https://8.8.8.8/v1", "models": [model], "status": "connected"}
    provider = build_connection_provider(connection, "k", model, Settings(), reasoning_effort="high")
    assert _adapter(provider).build_request(_request())[field] == expected
