"""Conditional edges. Pure functions of the state, so every transition rule has a unit test."""

from __future__ import annotations

from athena.graph.state import AthenaState

SPECIALISTS = ("researcher", "operator")


def route_after_supervisor(state: AthenaState) -> str:
    if state["escalation"] is not None:
        return "human_review"
    if state["final_answer"] is not None:
        return "finalize"
    if state["active_agent"] in SPECIALISTS:
        return state["active_agent"]
    return "supervisor"


def route_after_specialist(state: AthenaState) -> str:
    if state["escalation"] is not None:
        return "human_review"
    if state["pending_tool_calls"]:
        return "tools"
    if state["active_agent"] == "supervisor":
        return "supervisor"
    return state["active_agent"]


def route_after_tools(state: AthenaState) -> str:
    return state["active_agent"]


def route_after_review(state: AthenaState) -> str:
    if state["status"] == "rejected":
        return "finalize"
    if state["pending_tool_calls"]:
        return "tools"
    return state["active_agent"]
