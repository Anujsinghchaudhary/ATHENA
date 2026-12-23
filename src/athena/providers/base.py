"""The single LLM interface agents use, plus the shared retry and tracing wrapper."""

from __future__ import annotations

import logging
import time
from typing import Protocol, runtime_checkable

from opentelemetry.trace import Status, StatusCode
from tenacity import (
    Retrying,
    before_sleep_log,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential_jitter,
)

from athena.models import CompletionRequest, CompletionResponse
from athena.tracing import get_tracer

log = logging.getLogger(__name__)


class ProviderError(Exception):
    """Base class for provider failures, already classified by the adapter."""


class TransientProviderError(ProviderError):
    """Worth retrying: connection errors, timeouts, HTTP 408/409/429/5xx."""


class PermanentProviderError(ProviderError):
    """Retrying will not help: bad request, auth failure, missing replay interaction."""


@runtime_checkable
class LLMProvider(Protocol):
    name: str
    model: str

    def complete(self, request: CompletionRequest) -> CompletionResponse: ...


def is_transient_status(status_code: int) -> bool:
    return status_code in (408, 409, 429) or status_code >= 500


class ResilientProvider:
    """Wraps an adapter with bounded tenacity retries and one OpenTelemetry span per attempt.

    The adapters disable SDK-level retries, so this is the only retry policy for LLM calls. Each adapter
    applies its own per-request timeout.
    """

    def __init__(self, inner: LLMProvider, *, max_attempts: int = 3, max_wait_s: float = 20.0) -> None:
        self.inner = inner
        self.name = inner.name
        self.model = inner.model
        self._max_attempts = max_attempts
        self._max_wait_s = max_wait_s

    def complete(self, request: CompletionRequest) -> CompletionResponse:
        retrying = Retrying(
            stop=stop_after_attempt(self._max_attempts),
            wait=wait_exponential_jitter(multiplier=1.0, max=self._max_wait_s),
            retry=retry_if_exception_type(TransientProviderError),
            before_sleep=before_sleep_log(log, logging.WARNING),
            reraise=True,
        )
        for attempt in retrying:
            with attempt:
                return self._traced_call(request, attempt.retry_state.attempt_number)
        raise AssertionError("unreachable")  # pragma: no cover

    def _traced_call(self, request: CompletionRequest, attempt_number: int) -> CompletionResponse:
        tracer = get_tracer()
        with tracer.start_as_current_span(f"gen_ai.chat {self.model}") as span:
            span.set_attribute("gen_ai.operation.name", "chat")
            span.set_attribute("gen_ai.provider.name", self.name)
            span.set_attribute("gen_ai.request.model", self.model)
            span.set_attribute("gen_ai.request.max_tokens", request.max_output_tokens)
            span.set_attribute("athena.agent", request.agent)
            span.set_attribute("athena.llm.attempt", attempt_number)
            span.set_attribute("athena.llm.message_count", len(request.messages))
            span.set_attribute("athena.llm.tools_offered", [t.name for t in request.tools])
            started = time.monotonic()
            try:
                response = self.inner.complete(request)
            except ProviderError as exc:
                span.set_status(Status(StatusCode.ERROR, type(exc).__name__))
                span.set_attribute("error.type", type(exc).__name__)
                span.set_attribute("athena.llm.transient", isinstance(exc, TransientProviderError))
                raise
            span.set_attribute("gen_ai.response.model", response.model)
            if response.response_id:
                span.set_attribute("gen_ai.response.id", response.response_id)
            span.set_attribute("gen_ai.response.finish_reasons", [response.stop_reason])
            span.set_attribute("gen_ai.usage.input_tokens", response.usage.input_tokens)
            span.set_attribute("gen_ai.usage.output_tokens", response.usage.output_tokens)
            span.set_attribute("athena.llm.tool_calls", [c.name for c in response.tool_calls])
            span.set_attribute("athena.llm.latency_ms", int((time.monotonic() - started) * 1000))
            return response
