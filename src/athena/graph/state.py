"""Typed state schema for the ATHENA graph. Values are plain JSON so checkpoints need no custom types."""

from __future__ import annotations

from typing import Any, Literal, TypedDict

RunStatus = Literal["running", "completed", "rejected"]


class AthenaState(TypedDict):
    run_id: str
    task: str
    provider: str
    max_steps: int
    step_budget: int
    step_count: int
    active_agent: str
    # Supervisor conversation: task, delegations, specialist reports (as delegate results).
    supervisor_messages: list[dict[str, Any]]
    # Conversation of the current specialist. Reset on each delegation.
    agent_messages: list[dict[str, Any]]
    # Id of the supervisor's delegate call the current specialist will answer.
    delegation_call_id: str | None
    pending_tool_calls: list[dict[str, Any]]
    approved_call_ids: list[str]
    invalid_streak: int
    escalation: dict[str, Any] | None
    last_decision: dict[str, Any] | None
    # Side-effecting tool results, for the run summary written to long-term memory.
    actions: list[dict[str, Any]]
    status: RunStatus
    final_answer: str | None
    # The run's creator. Scopes long-term memory to that user. Missing in runs checkpointed before it existed.
    owner: str | None


def initial_state(
    *, run_id: str, task: str, provider: str, max_steps: int, owner: str | None = None
) -> AthenaState:
    return AthenaState(
        run_id=run_id,
        task=task,
        provider=provider,
        max_steps=max_steps,
        step_budget=max_steps,
        step_count=0,
        active_agent="supervisor",
        supervisor_messages=[{"role": "user", "content": task}],
        agent_messages=[],
        delegation_call_id=None,
        pending_tool_calls=[],
        approved_call_ids=[],
        invalid_streak=0,
        escalation=None,
        last_decision=None,
        actions=[],
        status="running",
        final_answer=None,
        owner=owner,
    )
