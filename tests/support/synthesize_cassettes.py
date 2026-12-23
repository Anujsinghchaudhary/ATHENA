"""Builds tests/cassettes/llm/openai.yaml and anthropic.yaml for the recorded scenario.

No provider API keys were available when ATHENA was built, so these cassettes are synthesized rather than
recorded: the real adapters and SDKs run the scenario against an in-process mock transport whose responses
follow the documented wire formats (OpenAI Responses API object; Anthropic Messages API message with thinking,
text and tool_use blocks). The request bodies in the cassettes are exactly what the adapters sent.

To replace them with real recordings: delete the two files, set the API keys, and run the scenario with
ATHENA_LLM_MODE=record (for example through the Compose stack, or ``pytest tests/unit/test_provider_parity.py``
with ATHENA_LLM_MODE=record in the environment).

Usage: ``uv run python -m tests.support.synthesize_cassettes``
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

import httpx2
import yaml

from athena.config import Settings
from athena.providers.replay import conversation_key
from tests.support.harness import run_scenario
from tests.support.paths import CASSETTE_DIR
from tests.support.scenario import AGENT_TAGS, STEPS, Step

CREATED_AT = 1798016400  # 2026-12-23T09:00:00Z, fixed so regenerated cassettes are identical
_REQUEST_HEADERS_KEPT = ("content-type", "anthropic-version", "accept")


def _id(*parts: str, length: int = 24) -> str:
    return hashlib.sha256("/".join(parts).encode()).hexdigest()[:length]


def _tokens(text: str) -> int:
    return max(1, len(text) // 4)


def openai_response(body: dict[str, Any], step: Step, key: str) -> dict[str, Any]:
    output: list[dict[str, Any]] = [
        {
            "type": "reasoning",
            "id": f"rs_{_id('openai', key, 'rs', length=48)}",
            "summary": [],
            # Opaque to clients; the API decrypts it when the item is sent back.
            "encrypted_content": "gAAAAAB" + _id("openai", key, "enc", length=64),
        }
    ]
    for index, (name, arguments) in enumerate(step.calls):
        output.append(
            {
                "type": "function_call",
                "id": f"fc_{_id('openai', key, 'fc', str(index), length=48)}",
                "call_id": f"call_{_id('openai', key, 'call', str(index))}",
                "name": name,
                "arguments": json.dumps(arguments, ensure_ascii=False),
                "status": "completed",
            }
        )
    if step.text:
        output.append(
            {
                "type": "message",
                "id": f"msg_{_id('openai', key, 'msg', length=48)}",
                "status": "completed",
                "role": "assistant",
                "content": [{"type": "output_text", "text": step.text, "annotations": [], "logprobs": []}],
            }
        )
    input_tokens = _tokens(json.dumps(body))
    output_tokens = _tokens(json.dumps(output)) + 64
    return {
        "id": f"resp_{_id('openai', key, 'resp', length=48)}",
        "object": "response",
        "access_programs": None,
        "created_at": CREATED_AT,
        "status": "completed",
        "completed_at": CREATED_AT + 2,
        "error": None,
        "incomplete_details": None,
        "instructions": body["instructions"],
        "max_output_tokens": body["max_output_tokens"],
        "model": body["model"],
        "output": output,
        "parallel_tool_calls": True,
        "previous_response_id": None,
        "reasoning": {"effort": body["reasoning"]["effort"], "summary": None},
        "store": False,
        "temperature": 1.0,
        "text": {"format": {"type": "text"}},
        "tool_choice": "auto",
        "tools": body["tools"],
        "top_p": 1.0,
        "truncation": "disabled",
        "usage": {
            "input_tokens": input_tokens,
            "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
            "output_tokens": output_tokens,
            "output_tokens_details": {"reasoning_tokens": 64},
            "total_tokens": input_tokens + output_tokens,
        },
        "user": None,
        "metadata": {},
    }


def anthropic_response(body: dict[str, Any], step: Step, key: str) -> dict[str, Any]:
    content: list[dict[str, Any]] = [
        {"type": "thinking", "thinking": step.reasoning, "signature": "Eq" + _id("anthropic", key, "sig", length=64)}
    ]
    if step.text:
        content.append({"type": "text", "text": step.text, "citations": None})
    for index, (name, arguments) in enumerate(step.calls):
        content.append(
            {
                "type": "tool_use",
                "id": f"toolu_01{_id('anthropic', key, 'tool', str(index))}",
                "name": name,
                "input": arguments,
            }
        )
    input_tokens = _tokens(json.dumps(body))
    output_tokens = _tokens(json.dumps(content))
    return {
        "id": f"msg_01{_id('anthropic', key, 'msg')}",
        "type": "message",
        "role": "assistant",
        "model": body["model"],
        "content": content,
        "stop_reason": "tool_use" if step.calls else "end_turn",
        "stop_sequence": None,
        "stop_details": None,
        "container": None,
        "diagnostics": None,
        "usage": {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": 0,
            "cache_creation": {"ephemeral_1h_input_tokens": 0, "ephemeral_5m_input_tokens": 0},
            "output_tokens_details": {"thinking_tokens": _tokens(step.reasoning)},
            "server_tool_use": None,
            "service_tier": "standard",
            "inference_geo": "global",
            "speed": "standard",
        },
    }


class Synthesizer:
    def __init__(self, provider: str) -> None:
        self.provider = provider
        self.interactions: list[dict[str, Any]] = []

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        conv = conversation_key(request.url.path, body)
        agent = AGENT_TAGS[conv["agent"]]
        step_key = (agent, len(conv["calls"]))
        step = STEPS[step_key]
        key = f"{agent}:{step_key[1]}"
        if self.provider == "openai":
            payload = openai_response(body, step, key)
            headers = {"content-type": "application/json", "x-request-id": f"req_{_id('openai', key, 'req')}"}
        else:
            payload = anthropic_response(body, step, key)
            headers = {"content-type": "application/json", "request-id": f"req_01{_id('anthropic', key, 'req')}"}
        text = json.dumps(payload, ensure_ascii=False)
        self.interactions.append(
            {
                "request": {
                    "method": request.method,
                    "uri": str(request.url),
                    "body": request.content.decode("utf-8"),
                    "headers": {k: [v] for k, v in request.headers.items() if k.lower() in _REQUEST_HEADERS_KEPT},
                },
                "response": {
                    "status": {"code": 200, "message": "OK"},
                    "headers": {k: [v] for k, v in headers.items()},
                    "body": {"string": text},
                    "http_version": "HTTP/1.1",
                },
            }
        )
        return httpx2.Response(200, headers=headers, content=text.encode("utf-8"))


def synthesize(provider: str) -> int:
    synth = Synthesizer(provider)
    settings = Settings(llm_mode="live", llm_max_attempts=1, OPENAI_API_KEY="synthesized", ANTHROPIC_API_KEY="synthesized")
    with httpx2.Client(transport=httpx2.MockTransport(synth.handle)) as client:
        result = run_scenario(provider, settings, http_client=client)
    if result.values["status"] != "completed":
        raise SystemExit(f"{provider}: scenario ended with status {result.values['status']}")
    CASSETTE_DIR.mkdir(parents=True, exist_ok=True)
    path = CASSETTE_DIR / f"{provider}.yaml"
    header = (
        "# SYNTHESIZED, not recorded: see tests/support/synthesize_cassettes.py. Responses follow the documented\n"
        "# wire format; requests are exactly what ATHENA's adapter sent. Re-record with ATHENA_LLM_MODE=record.\n"
    )
    document = yaml.safe_dump({"interactions": synth.interactions, "version": 1}, sort_keys=False, allow_unicode=True, width=120)
    path.write_text(header + document, encoding="utf-8", newline="\n")
    return len(synth.interactions)


def main() -> None:
    for provider in ("openai", "anthropic"):
        count = synthesize(provider)
        print(f"{provider}: {count} interactions -> {CASSETTE_DIR / (provider + '.yaml')}")


if __name__ == "__main__":
    main()
