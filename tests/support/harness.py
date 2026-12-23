"""Runs the real graph in-process: real provider adapters and SDKs, in-memory checkpointer and tools."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

import httpx2
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from athena.config import Settings
from athena.graph import GraphDeps, compile_graph, initial_state, recursion_limit
from athena.models import CompletionRequest, CompletionResponse
from athena.providers import LLMProvider, build_provider
from athena.tools import InMemoryToolExecutor
from tests.support.scenario import TASK, FakeMemory, FakeSearch


class RecordingProvider:
    """Records every normalized response so tests can compare providers."""

    def __init__(self, inner: LLMProvider) -> None:
        self.inner = inner
        self.name = inner.name
        self.model = inner.model
        self.responses: list[tuple[str, CompletionResponse]] = []

    def complete(self, request: CompletionRequest) -> CompletionResponse:
        response = self.inner.complete(request)
        self.responses.append((request.agent, response))
        return response


@dataclass
class ScenarioResult:
    values: dict[str, Any]
    provider: RecordingProvider
    executor: InMemoryToolExecutor
    memory: FakeMemory
    events: list[tuple[str, str, dict[str, Any]]] = field(default_factory=list)
    escalations: list[dict[str, Any]] = field(default_factory=list)

    def tool_calls(self) -> list[tuple[str, str, dict[str, Any]]]:
        return [(agent, c.name, c.arguments) for agent, r in self.provider.responses for c in r.tool_calls]


def replay_settings(**overrides: Any) -> Settings:
    from tests.support.paths import CASSETTE_DIR

    return Settings(llm_mode="replay", cassette_dir=CASSETTE_DIR, llm_max_attempts=1, **overrides)


def run_scenario(
    provider_name: str,
    settings: Settings,
    *,
    task: str = TASK,
    http_client: httpx2.Client | None = None,
    decision: str = "approve",
    search: FakeSearch | None = None,
) -> ScenarioResult:
    provider = RecordingProvider(build_provider(provider_name, settings, http_client=http_client))  # type: ignore[arg-type]
    executor = InMemoryToolExecutor(search=search or FakeSearch())
    memory = FakeMemory()
    events: list[tuple[str, str, dict[str, Any]]] = []
    deps = GraphDeps(
        settings=settings,
        provider_for=lambda _: provider,
        executor=executor,
        memory=memory,
        audit=lambda run_id, actor, event, data: events.append((actor, event, data)),
    )
    graph = compile_graph(deps, InMemorySaver())
    run_id = str(uuid.uuid4())
    config = {"configurable": {"thread_id": run_id}, "recursion_limit": recursion_limit(settings.max_steps)}
    graph.invoke(
        initial_state(run_id=run_id, task=task, provider=provider_name, max_steps=settings.max_steps),
        config,
        durability="sync",
    )
    escalations: list[dict[str, Any]] = []
    for _ in range(10):
        snapshot = graph.get_state(config)
        if not snapshot.interrupts:
            break
        escalation = snapshot.interrupts[0].value
        escalations.append(escalation)
        graph.invoke(
            Command(resume={"escalation_id": escalation["id"], "decision": decision, "reviewer": "pytest"}),
            config,
            durability="sync",
        )
    values = graph.get_state(config).values
    return ScenarioResult(values, provider, executor, memory, events, escalations)
