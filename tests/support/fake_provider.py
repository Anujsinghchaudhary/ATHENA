"""A fake OpenAI-compatible provider (models list + Chat Completions with tool calls) for end-to-end tests.

It runs on the host, bound to 127.0.0.1; the API and worker containers reach it at http://host.docker.internal:<port>
like a local Ollama. It plays the recorded scenario (tests/support/scenario.py): the reply depends on the agent
(first line of the system message) and on how many tool calls that agent's conversation already holds.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from tests.support.scenario import AGENT_TAGS, STEPS, Step

API_KEY = "fake-provider-key-0123456789"
MODELS = ["fake-llm-1", "fake-llm-2"]
# Answered like MODELS but not listed by /v1/models; supports_vision says yes for it (llava), so runs on it send
# images. Tests that need it save it in the connection's model list themselves.
VISION_MODEL = "fake-llava-1"
REPLY_PREFIX = "Reply received: "


class FakeProvider:
    def __init__(self, *, kiro: bool = False) -> None:
        self.kiro = kiro
        self.requests: list[dict[str, Any]] = []
        handler = self._handler()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://host.docker.internal:{self.port}/v1"

    def __enter__(self) -> FakeProvider:
        self.thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.server.shutdown()
        self.server.server_close()

    def chat_requests(self) -> list[dict[str, Any]]:
        return [r for r in self.requests if r["path"].endswith("/chat/completions")]

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                return None

            def _send(self, status: int, body: dict[str, Any]) -> None:
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _authorized(self) -> bool:
                return self.headers.get("Authorization") == f"Bearer {API_KEY}"

            def do_GET(self) -> None:  # noqa: N802
                fake.requests.append({"path": self.path, "authorization": self.headers.get("Authorization")})
                if not self._authorized():
                    self._send(401, {"error": {"message": "invalid key"}})
                elif self.path == "/v1/models":
                    ids = ["kiro_default", "bot_research"] if fake.kiro else MODELS
                    self._send(200, {"object": "list", "data": [{"id": i, "object": "model"} for i in ids]})
                else:
                    self._send(404, {"error": {"message": "not found"}})

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length) or b"{}")
                fake.requests.append({"path": self.path, "authorization": self.headers.get("Authorization"),
                                      "body": body})
                if not self._authorized():
                    self._send(401, {"error": {"message": "invalid key"}})
                    return
                if self.path != "/v1/chat/completions" or body.get("model") not in (*MODELS, VISION_MODEL):
                    self._send(404, {"error": {"message": "unknown model or path"}})
                    return
                self._send(200, completion(body))

        return Handler


def text_of(content: Any) -> str:
    """A message's text: a string, or the text parts of a content list (messages with images)."""
    if isinstance(content, str):
        return content
    return "".join(part.get("text", "") for part in content or [] if part.get("type") == "text")


def completion(body: dict[str, Any]) -> dict[str, Any]:
    messages = body["messages"]
    agent = AGENT_TAGS[messages[0]["content"].strip().splitlines()[0]]
    done = sum(len(m.get("tool_calls") or []) for m in messages if m["role"] == "assistant")
    if agent == "supervisor" and done and messages[-1]["role"] == "user":  # a reply to the finished run
        step = Step("supervisor", calls=[("finish", {"answer": f"{REPLY_PREFIX}{text_of(messages[-1]['content'])}"})])
    else:
        step = STEPS[(agent, done)]
    message: dict[str, Any] = {"role": "assistant", "content": step.text or None}
    if step.calls:
        message["tool_calls"] = [
            {"id": f"call_{agent}_{done}_{i}", "type": "function",
             "function": {"name": name, "arguments": json.dumps(arguments)}}
            for i, (name, arguments) in enumerate(step.calls)
        ]
    return {
        "id": f"chatcmpl-{agent}-{done}", "object": "chat.completion", "created": 1798016400, "model": body["model"],
        "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls" if step.calls else "stop"}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
    }
