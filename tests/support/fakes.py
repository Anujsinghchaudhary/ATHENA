"""Scripted provider and graph builder for state-machine unit tests."""

from __future__ import annotations

import uuid
from collections import defaultdict
from typing import Any

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from athena.config import Settings
from athena.graph import (
    GraphDeps,
    compile_graph,
    follow_up_input,
    initial_state,
    recursion_limit,
)
from athena.models import CompletionRequest, CompletionResponse, ToolCall
from athena.tools import InMemoryToolExecutor
from tests.support.scenario import FakeMemory, FakeSearch


def call(name: str, **arguments: Any) -> ToolCall:
    return ToolCall(id=f"call_{uuid.uuid4().hex[:10]}", name=name, arguments=arguments)


def tool_turn(*calls: ToolCall) -> CompletionResponse:
    return CompletionResponse(provider="scripted", model="scripted", stop_reason="tool_use", tool_calls=list(calls))


def text_turn(text: str, stop_reason: str = "end_turn") -> CompletionResponse:
    return CompletionResponse(provider="scripted", model="scripted", stop_reason=stop_reason, text=text)  # type: ignore[arg-type]


class ScriptedProvider:
    name = "scripted"
    model = "scripted"

    def __init__(self, script: dict[str, list[CompletionResponse]]) -> None:
        self.script = {agent: list(turns) for agent, turns in script.items()}
        self.requests: list[CompletionRequest] = []
        self.counts: dict[str, int] = defaultdict(int)

    def complete(self, request: CompletionRequest) -> CompletionResponse:
        self.requests.append(request)
        turns = self.script.get(request.agent) or []
        index = self.counts[request.agent]
        self.counts[request.agent] += 1
        if index >= len(turns):
            raise AssertionError(f"no scripted turn {index} for {request.agent}")
        return turns[index]


class GraphHarness:
    def __init__(self, script: dict[str, list[CompletionResponse]], *, max_steps: int = 12,
                 search: FakeSearch | None = None, images: Any = None, vision: bool = True) -> None:
        self.settings = Settings(max_steps=max_steps)
        self.provider = ScriptedProvider(script)
        self.executor = InMemoryToolExecutor(search=search or FakeSearch())
        self.memory = FakeMemory()
        self.events: list[tuple[str, str, dict[str, Any]]] = []
        deps = GraphDeps(
            settings=self.settings,
            provider_for=lambda _: self.provider,
            executor=self.executor,
            memory=self.memory,
            audit=lambda run_id, actor, event, data: self.events.append((actor, event, data)),
            images=images,
            vision_for=lambda _ref: vision,
        )
        self.graph = compile_graph(deps, InMemorySaver())
        self.run_id = str(uuid.uuid4())
        self.config = {"configurable": {"thread_id": self.run_id}, "recursion_limit": recursion_limit(max_steps)}
        self.max_steps = max_steps

    def start(self, task: str = "Investigate the EU checkout failures.", owner: str | None = None,
              agent_profile: dict[str, Any] | None = None) -> dict[str, Any]:
        self.graph.invoke(
            initial_state(run_id=self.run_id, task=task, provider="scripted", max_steps=self.max_steps,
                          owner=owner, agent_profile=agent_profile),
            self.config,
            durability="sync",
        )
        return self.state()

    def start_with_images(self, task: str, images: list[dict[str, Any]]) -> dict[str, Any]:
        """Start a run whose task has these image references (as athena.runner does)."""
        self.graph.invoke(
            initial_state(run_id=self.run_id, task=task, provider="scripted", max_steps=self.max_steps,
                          images=images),
            self.config,
            durability="sync",
        )
        return self.state()

    def follow_up(self, message: str, followup_id: str = "f1") -> dict[str, Any]:
        """The requester replies to the finished run (as athena.runner does)."""
        self.graph.invoke(follow_up_input(self.state(), followup_id=followup_id, message=message), self.config,
                          durability="sync")
        return self.state()

    def state(self) -> dict[str, Any]:
        return self.graph.get_state(self.config).values

    def pending(self) -> dict[str, Any] | None:
        snapshot = self.graph.get_state(self.config)
        return snapshot.interrupts[0].value if snapshot.interrupts else None

    def decide(self, decision: str, comment: str = "") -> dict[str, Any]:
        escalation = self.pending()
        assert escalation is not None, "no pending escalation"
        self.graph.invoke(
            Command(resume={"escalation_id": escalation["id"], "decision": decision, "reviewer": "pytest",
                            "comment": comment}),
            self.config,
            durability="sync",
        )
        return self.state()
