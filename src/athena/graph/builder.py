"""Assembles the explicit state machine described in docs/design.md."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from athena.graph import routing
from athena.graph.nodes import GraphDeps, Nodes
from athena.graph.state import AthenaState
from athena.tracing import get_tracer

NODE_NAMES = ("supervisor", "researcher", "operator", "tools", "human_review", "finalize")


def _traced_node(name: str, fn: Callable[[AthenaState], dict[str, Any]]) -> Callable[[AthenaState], dict[str, Any]]:
    def node(state: AthenaState) -> dict[str, Any]:
        with get_tracer().start_as_current_span(f"athena.node.{name}") as span:
            span.set_attribute("athena.node", name)
            span.set_attribute("athena.step_count", state["step_count"])
            span.set_attribute("athena.step_budget", state["step_budget"])
            span.set_attribute("athena.active_agent", state["active_agent"])
            update = fn(state)
            if update.get("escalation"):
                span.set_attribute("athena.escalation.kind", update["escalation"]["kind"])
            span.set_attribute("athena.update_keys", sorted(update))
            return update

    node.__name__ = name
    return node


def _traced_route(source: str, fn: Callable[[AthenaState], str]) -> Callable[[AthenaState], str]:
    def route(state: AthenaState) -> str:
        target = fn(state)
        with get_tracer().start_as_current_span("athena.transition") as span:
            span.set_attribute("athena.from", source)
            span.set_attribute("athena.to", target)
            span.set_attribute("athena.step_count", state["step_count"])
        return target

    route.__name__ = f"route_after_{source}"
    return route


def recursion_limit(max_steps: int) -> int:
    """Backstop only: each invocation stops at an interrupt before the step budget runs out."""
    return 3 * max_steps + 10


def build_graph(deps: GraphDeps) -> StateGraph:
    nodes = Nodes(deps)
    graph = StateGraph(AthenaState)
    for name in NODE_NAMES:
        graph.add_node(name, _traced_node(name, getattr(nodes, name)))

    graph.add_edge(START, "supervisor")
    graph.add_conditional_edges(
        "supervisor",
        _traced_route("supervisor", routing.route_after_supervisor),
        ["human_review", "finalize", "researcher", "operator", "supervisor"],
    )
    for specialist in routing.SPECIALISTS:
        graph.add_conditional_edges(
            specialist,
            _traced_route(specialist, routing.route_after_specialist),
            ["human_review", "tools", "supervisor", specialist],
        )
    graph.add_conditional_edges(
        "tools", _traced_route("tools", routing.route_after_tools), list(routing.SPECIALISTS)
    )
    graph.add_conditional_edges(
        "human_review",
        _traced_route("human_review", routing.route_after_review),
        ["finalize", "tools", "supervisor", "researcher", "operator"],
    )
    graph.add_edge("finalize", END)
    return graph


def compile_graph(deps: GraphDeps, checkpointer: BaseCheckpointSaver) -> CompiledStateGraph:
    return build_graph(deps).compile(checkpointer=checkpointer)
