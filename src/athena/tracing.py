"""OpenTelemetry setup. Spans go to an OTLP/HTTP endpoint (Jaeger in Docker Compose)."""

from __future__ import annotations

import contextlib
import contextvars
from collections.abc import Iterator

from opentelemetry import context as otel_context
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, Span, SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

from athena.config import Settings

RUN_ID_ATTR = "athena.run_id"
_current_run_id: contextvars.ContextVar[str | None] = contextvars.ContextVar("athena_run_id", default=None)
_provider: TracerProvider | None = None


class _RunIdProcessor(SpanProcessor):
    """Stamps every span with the run being executed, so one Jaeger tag query finds a whole run."""

    def on_start(self, span: Span, parent_context: otel_context.Context | None = None) -> None:
        run_id = _current_run_id.get()
        if run_id:
            span.set_attribute(RUN_ID_ATTR, run_id)

    def on_end(self, span: ReadableSpan) -> None:  # pragma: no cover - nothing to do
        return None


def init_tracing(settings: Settings, component: str) -> None:
    """Install the tracer provider once per process. Call it after fork in Celery pool children."""
    global _provider
    if _provider is not None:
        return
    provider = TracerProvider(resource=Resource.create({"service.name": f"{settings.service_name}-{component}"}))
    provider.add_span_processor(_RunIdProcessor())
    if settings.otlp_traces_endpoint:
        exporter = OTLPSpanExporter(endpoint=settings.otlp_traces_endpoint, timeout=5)
        provider.add_span_processor(BatchSpanProcessor(exporter, schedule_delay_millis=500))
    trace.set_tracer_provider(provider)
    _provider = provider


def flush_tracing(timeout_ms: int = 5000) -> None:
    if _provider is not None:
        _provider.force_flush(timeout_ms)


def get_tracer() -> trace.Tracer:
    return trace.get_tracer("athena")


@contextlib.contextmanager
def run_context(run_id: str) -> Iterator[None]:
    token = _current_run_id.set(run_id)
    try:
        yield
    finally:
        _current_run_id.reset(token)


def current_trace_id() -> str | None:
    ctx = trace.get_current_span().get_span_context()
    return format(ctx.trace_id, "032x") if ctx.is_valid else None
