"""Typed state schema for the ATHENA graph. Values are plain JSON so checkpoints need no custom types."""

from __future__ import annotations

from typing import Any, Literal, TypedDict

from athena.models import ImageRef, Message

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
    # Id of the requester's latest follow-up message applied to this conversation (athena.runner).
    followup_id: str | None
    # The run's reasoning effort; None uses the server setting. Missing in runs checkpointed before it existed.
    reasoning_effort: str | None
    # Snapshot of the custom agent and skills the requester chose (athena.agents.build_profile); None when none.
    # Missing in runs checkpointed before it existed.
    agent_profile: dict[str, Any] | None


def initial_state(
    *, run_id: str, task: str, provider: str, max_steps: int, owner: str | None = None,
    reasoning_effort: str | None = None, agent_profile: dict[str, Any] | None = None,
    images: list[dict[str, Any]] | None = None,
) -> AthenaState:
    """``images``: references (athena.repository.image_ref) to the images attached to the task, never their bytes."""
    task_message: dict[str, Any] = {"role": "user", "content": task}
    if images:
        task_message["images"] = list(images)
    return AthenaState(
        run_id=run_id,
        task=task,
        provider=provider,
        max_steps=max_steps,
        step_budget=max_steps,
        step_count=0,
        active_agent="supervisor",
        supervisor_messages=[task_message],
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
        followup_id=None,
        reasoning_effort=reasoning_effort,
        agent_profile=agent_profile,
    )


def _dump(message: Message) -> dict[str, Any]:
    return message.model_dump(mode="json", exclude_none=True)


FINISH_DELIVERED = "Your answer was shown to the requester. Their reply follows."
STEP_STOPPED = "This step did not finish: the run stopped. The requester's reply follows."


def follow_up_input(values: dict[str, Any], *, followup_id: str, message: str,
                    images: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Graph input that continues a finished run with the requester's reply.

    The supervisor sees its whole conversation, then the reply as a new user turn. Every tool call still without
    a result (the ``finish`` call, or a delegation a rejection stopped) gets one first, because both provider APIs
    require a result for every call. The step budget restarts from the steps already used. ``images`` are
    references to the images attached to the reply.
    """
    messages = list(values.get("supervisor_messages") or [])
    answered = {m.get("tool_call_id") for m in messages if m.get("role") == "tool"}
    for entry in list(messages):
        if entry.get("role") != "assistant":
            continue
        for call in entry.get("tool_calls") or []:
            if call.get("id") in answered:
                continue
            content = FINISH_DELIVERED if call.get("name") == "finish" else STEP_STOPPED
            messages.append(_dump(Message(role="tool", content=content, tool_call_id=call.get("id"),
                                          tool_name=call.get("name"))))
    messages.append(_dump(Message(role="user", content=message,
                                  images=[ImageRef.model_validate(ref) for ref in images] if images else None)))
    step_count = int(values.get("step_count") or 0)
    return {
        "supervisor_messages": messages,
        "status": "running",
        "final_answer": None,
        "active_agent": "supervisor",
        "agent_messages": [],
        "delegation_call_id": None,
        "pending_tool_calls": [],
        "approved_call_ids": [],
        "invalid_streak": 0,
        "escalation": None,
        "last_decision": None,
        "step_budget": step_count + int(values.get("max_steps") or 12),
        "followup_id": followup_id,
    }