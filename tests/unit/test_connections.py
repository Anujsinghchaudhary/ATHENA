"""Provider connections: catalog, URL guard, key encryption, verification probes, refs and the Chat Completions
adapter. HTTP is served by in-process mock transports; nothing reaches a real provider."""

from __future__ import annotations

import json

import httpx2
import pytest
from openai.types.chat import ChatCompletion
from pydantic import SecretStr

from athena.config import Settings
from athena.connections import catalog, secrets
from athena.connections.probe import probe
from athena.connections.urls import UnsafeUrl, normalize
from athena.models import CompletionRequest, Message, ToolCall, ToolSpec
from athena.providers import PermanentProviderError, TransientProviderError, refs
from athena.providers.chat_completions import ChatCompletionsProvider, to_chat_messages
from athena.providers.factory import build_connection_provider


# Catalog ------------------------------------------------------------------------------------------------
def test_catalog_has_kiro_and_marks_it_not_runnable():
    kiro = catalog.preset("kiro")
    assert kiro.family == "kiro_crew" and kiro.runnable is False
    assert "function tools" in kiro.note
    assert {p.key for p in catalog.PRESETS} >= {"openai", "anthropic", "kiro", "openrouter", "groq", "ollama", "custom"}
    assert all(p.base_url.startswith(("https://", "http://host.docker.internal")) for p in catalog.PRESETS if p.base_url)
    with pytest.raises(ValueError):
        catalog.preset("nope")


# URL guard ----------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "url",
    ["ftp://example.com", "http://127.0.0.1:8000/v1", "http://localhost:11434/v1", "http://postgres:5432",
     "http://169.254.169.254/latest", "https://user:pw@example.com/v1", "https://example.com/v1?x=1", "", "http://"],
)
def test_unsafe_urls_are_rejected(url):
    with pytest.raises(UnsafeUrl):
        normalize(url)


def test_safe_urls_are_normalized():
    assert normalize("https://8.8.8.8/v1/") == "https://8.8.8.8/v1"
    assert normalize("http://10.0.0.5:11434/v1") == "http://10.0.0.5:11434/v1"  # LAN model servers are allowed


# Encryption ---------------------------------------------------------------------------------------------
def test_api_keys_are_encrypted_and_hinted(tmp_path):
    settings = Settings(secrets_key_file=tmp_path / "k" / "fernet.key")
    with pytest.raises(secrets.SecretsUnavailable):
        secrets.encrypt(settings, "sk-test")
    assert secrets.ensure_key_file(settings.secrets_key_file) is True
    assert secrets.ensure_key_file(settings.secrets_key_file) is False  # never overwritten
    token = secrets.encrypt(settings, "sk-live-1234567890")
    assert "1234567890" not in token
    assert secrets.decrypt(settings, token) == "sk-live-1234567890"
    assert secrets.hint("sk-live-1234567890") == "…7890"
    other = Settings(secrets_key=SecretStr(secrets.Fernet.generate_key().decode()))
    with pytest.raises(secrets.SecretsUnavailable):
        secrets.decrypt(other, token)


# Probes -------------------------------------------------------------------------------------------------
def _transport(routes):
    seen = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return routes(request)

    return httpx2.MockTransport(handler), seen


def test_openai_probe_lists_chat_models_only():
    def routes(request):
        assert request.headers["authorization"] == "Bearer sk-good"
        return httpx2.Response(200, json={"data": [{"id": "gpt-6.2-sol"}, {"id": "text-embedding-4"},
                                                   {"id": "gpt-6-luna"}, {"id": "whisper-2"}]})

    transport, seen = _transport(routes)
    result = probe(catalog.preset("openai"), "", "sk-good", timeout_s=5, transport=transport)
    assert result.ok and result.models == ["gpt-6-luna", "gpt-6.2-sol"]
    assert result.message == "Connected · 2 models"
    assert str(seen[0].url) == "https://api.openai.com/v1/models"


def test_anthropic_probe_uses_its_headers():
    def routes(request):
        assert request.headers["x-api-key"] == "sk-ant-good" and request.headers["anthropic-version"]
        assert request.url.path == "/v1/models"
        return httpx2.Response(200, json={"data": [{"id": "claude-sonnet-5-6", "type": "model"}]})

    transport, _ = _transport(routes)
    assert probe(catalog.preset("anthropic"), "", "sk-ant-good", timeout_s=5, transport=transport).models == [
        "claude-sonnet-5-6"]


def test_openrouter_checks_the_key_and_keeps_tool_capable_models():
    def routes(request):
        if request.url.path.endswith("/key"):
            return httpx2.Response(200 if request.headers.get("authorization") == "Bearer sk-or-good" else 401, json={})
        return httpx2.Response(200, json={"data": [
            {"id": "openai/gpt-6.2-sol", "supported_parameters": ["tools", "max_tokens"]},
            {"id": "some/no-tools-model", "supported_parameters": ["max_tokens"]},
        ]})

    transport, _ = _transport(routes)
    good = probe(catalog.preset("openrouter"), "", "sk-or-good", timeout_s=5, transport=transport)
    assert good.ok and good.models == ["openai/gpt-6.2-sol"]
    bad = probe(catalog.preset("openrouter"), "", "sk-or-bad", timeout_s=5, transport=transport)
    assert not bad.ok and bad.message == "The provider rejected the API key." and bad.status_code == 401


@pytest.mark.parametrize(
    ("status", "message"),
    [(401, "rejected the API key"), (404, "no models endpoint"), (429, "rate-limiting"), (503, "had an error")],
)
def test_probe_failures_have_short_fixed_messages(status, message):
    transport, _ = _transport(lambda r: httpx2.Response(status, text="<html>secret internal page</html>"))
    result = probe(catalog.preset("groq"), "", "gsk_x", timeout_s=5, transport=transport)
    assert not result.ok and message in result.message
    assert "secret internal page" not in result.message


def test_probe_handles_unreachable_servers_and_bad_input():
    def refuse(request):
        raise httpx2.ConnectError("refused", request=request)

    transport, _ = _transport(refuse)
    assert "Cannot reach" in probe(catalog.preset("groq"), "", "k", timeout_s=5, transport=transport).message
    assert probe(catalog.preset("groq"), "", "", timeout_s=5).message == "Enter an API key."
    assert "loopback" in probe(catalog.preset("custom"), "http://127.0.0.1:9/v1", "", timeout_s=5).message
    redirect, _ = _transport(lambda r: httpx2.Response(302, headers={"location": "http://169.254.169.254/"}))
    assert "redirected" in probe(catalog.preset("groq"), "", "k", timeout_s=5, transport=redirect).message


def test_ollama_needs_no_key_and_drops_odd_model_ids():
    transport, seen = _transport(lambda r: httpx2.Response(200, json={"data": [
        {"id": "llama3.3:70b"}, {"id": "qwen3:8b"}, {"id": "![x](http://evil)"}, {"id": "a b"}]}))
    result = probe(catalog.preset("ollama"), "", "", timeout_s=5, transport=transport)
    assert result.ok and result.models == ["llama3.3:70b", "qwen3:8b"]
    assert "authorization" not in seen[0].headers


def test_kiro_probe_lists_agents():
    transport, seen = _transport(lambda r: httpx2.Response(200, json={"object": "list", "data": [
        {"id": "kiro_default"}, {"id": "bot_research"}]}))
    preset = catalog.preset("kiro")
    result = probe(preset, "http://192.168.65.254:5476/v1", "crew-token", timeout_s=5, transport=transport)
    assert result.ok and result.message == "Connected · 2 agents"
    assert str(seen[0].url) == "http://192.168.65.254:5476/v1/models"


# Refs and factory ---------------------------------------------------------------------------------------
def test_model_refs_round_trip():
    ref = refs.connection_ref("5b2f0d8e-1c2b-4d4e-9f00-123456789abc", "openai/gpt-6.2-sol")
    parsed = refs.parse(ref)
    assert parsed == refs.ConnectionRef("5b2f0d8e-1c2b-4d4e-9f00-123456789abc", "openai/gpt-6.2-sol")
    assert refs.parse("openai") == "openai"
    for bad in ("gemini", "connection:not-a-uuid/m", "connection:5b2f0d8e-1c2b-4d4e-9f00-123456789abc"):
        with pytest.raises(ValueError):
            refs.parse(bad)


def _connection(**overrides):
    base = {"id": "5b2f0d8e-1c2b-4d4e-9f00-123456789abc", "preset": "groq", "name": "Groq",
            "base_url": "https://8.8.8.8/openai/v1", "models": ["llama-4"], "status": "connected"}
    return {**base, **overrides}


def test_factory_refuses_kiro_unknown_models_and_unsafe_urls():
    settings = Settings()
    with pytest.raises(PermanentProviderError, match="function tools"):
        build_connection_provider(_connection(preset="kiro", models=["a"]), "t", "a", settings)
    with pytest.raises(PermanentProviderError, match="does not offer"):
        build_connection_provider(_connection(), "k", "other-model", settings)
    with pytest.raises(PermanentProviderError, match="loopback"):
        build_connection_provider(_connection(base_url="http://127.0.0.1/v1"), "k", "llama-4", settings)
    assert build_connection_provider(_connection(), "k", "llama-4", settings).name == "groq"


def test_connection_providers_do_not_follow_redirects():
    """A provider that answers 307 to an internal address must not get the worker to send the prompt there."""
    hits = []

    def handler(request):
        hits.append(str(request.url))
        if request.url.host != "169.254.169.254":
            return httpx2.Response(307, headers={"location": "http://169.254.169.254/latest/meta-data"})
        return httpx2.Response(200, json={})

    connection = _connection()
    provider = build_connection_provider(connection, "k", "llama-4", Settings())
    sdk_http = provider.inner._client._client  # the httpx2 client the factory gave the OpenAI SDK
    assert sdk_http.follow_redirects is False
    sdk_http._transport = httpx2.MockTransport(handler)
    with pytest.raises(PermanentProviderError, match="307"):
        provider.inner.complete(_request())
    assert hits == [f"{connection['base_url']}/chat/completions"]


# Chat Completions adapter -------------------------------------------------------------------------------
SPEC = ToolSpec(name="search_memory", description="Search.", parameters={
    "type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"], "additionalProperties": False})


def _request():
    return CompletionRequest(
        agent="researcher", system="ATHENA researcher agent.", tools=[SPEC], max_output_tokens=500,
        messages=[
            Message(role="user", content="Find it."),
            Message(role="assistant", tool_calls=[ToolCall(id="c1", name="search_memory", arguments={"query": "x"})]),
            Message(role="tool", tool_call_id="c1", tool_name="search_memory", content='{"r":1}'),
        ],
    )


def test_chat_messages_carry_tool_calls_and_results():
    assert to_chat_messages("SYS", _request().messages) == [
        {"role": "system", "content": "SYS"},
        {"role": "user", "content": "Find it."},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "search_memory", "arguments": '{"query":"x"}'}}]},
        {"role": "tool", "tool_call_id": "c1", "content": '{"r":1}'},
    ]


def _completion(message, finish="tool_calls"):
    return ChatCompletion.model_validate({
        "id": "chatcmpl-1", "object": "chat.completion", "created": 1, "model": "llama-4",
        "choices": [{"index": 0, "finish_reason": finish, "message": {"role": "assistant", **message}}],
        "usage": {"prompt_tokens": 9, "completion_tokens": 4, "total_tokens": 13},
    })


def _provider(handler=None):
    client = httpx2.Client(transport=httpx2.MockTransport(handler)) if handler else None
    return ChatCompletionsProvider(name="groq", model="llama-4", base_url="https://api.groq.com/openai/v1",
                                   api_key="k", timeout_s=5, http_client=client)


def test_chat_completions_request_and_tool_call_parsing():
    sent = {}

    def handler(request):
        sent.update(json.loads(request.content))
        return httpx2.Response(200, json=_completion({"content": None, "tool_calls": [
            {"id": "call_9", "type": "function", "function": {"name": "search_memory", "arguments": '{"query":"q"}'}},
            {"id": "call_10", "type": "function", "function": {"name": "search_memory", "arguments": '{"query": '}},
        ]}).model_dump(mode="json"))

    response = _provider(handler).complete(_request())
    assert sent["tools"][0] == {"type": "function", "function": {"name": "search_memory", "description": "Search.",
                                                                  "parameters": SPEC.parameters}}
    assert sent["messages"][0] == {"role": "system", "content": "ATHENA researcher agent."}
    assert response.stop_reason == "tool_use"
    assert response.tool_calls[0] == ToolCall(id="call_9", name="search_memory", arguments={"query": "q"})
    assert response.tool_calls[1].arguments_error.startswith("arguments are not valid JSON")
    assert (response.usage.input_tokens, response.usage.output_tokens) == (9, 4)


@pytest.mark.parametrize(("finish", "expected"), [("stop", "end_turn"), ("length", "max_tokens"),
                                                  ("content_filter", "refusal"), ("tool_calls", "error")])
def test_chat_completions_finish_reasons(finish, expected):
    # "tool_calls" with no calls in the message is an invalid turn (it would otherwise loop silently)
    response = _provider().parse_response(_completion({"content": "Done."}, finish=finish))
    assert response.stop_reason == expected and response.text == "Done."


@pytest.mark.parametrize(("status", "error"), [(429, TransientProviderError), (500, TransientProviderError),
                                               (400, PermanentProviderError), (401, PermanentProviderError)])
def test_chat_completions_errors_are_classified(status, error):
    with pytest.raises(error):
        _provider(lambda r: httpx2.Response(status, json={"error": {"message": "x"}})).complete(_request())
