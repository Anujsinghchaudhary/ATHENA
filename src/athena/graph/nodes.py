"""Graph nodes. Nodes contain no provider-specific code: they speak the internal schema only."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from langgraph.types import interrupt
from pydantic import ValidationError

from athena.config import Settings
from athena.graph import prompts
from athena.graph.state import AthenaState
from athena.graph.vision import ImageLoader, latest_images, prepare_images
from athena.models import (
    AgentName,
    CompletionRequest,
    CompletionResponse,
    Escalation,
    Message,
    ReviewDecision,
    ToolCall,
    utcnow_iso,
)
from athena.providers.base import LLMProvider
from athena.tools import (
    AGENT_TOOLS,
    CONTROL_ARGS,
    DELEGATE,
    FINISH,
    TOOLS,
    ToolExecutor,
    ToolOutcome,
    wrap_untrusted,
)


class AuditSink(Protocol):
    def __call__(self, run_id: str, actor: str, event: str, data: dict[str, Any]) -> None: ...


class MemoryWriter(Protocol):
    def remember_run(self, run_id: str, document: str, metadata: dict[str, Any]) -> None: ...


@dataclass
class GraphDeps:
    settings: Settings
    # (model ref) or (model ref, reasoning effort) -> provider.
    provider_for: Callable[..., LLMProvider]
    executor: ToolExecutor
    memory: MemoryWriter
    audit: AuditSink
    # Loads attached images' bytes for an LLM call (athena.repository.Repository.attachment_data). None: images
    # are replaced by a placeholder.
    images: ImageLoader | None = None
    # model ref -> whether that model can view images. None: assume it can.
    vision_for: Callable[[str], bool] | None = None


def _dump(message: Message) -> dict[str, Any]:
    return message.model_dump(mode="json", exclude_none=True)


def _messages(raw: list[dict[str, Any]]) -> list[Message]:
    return [Message.model_validate(m) for m in raw]


def _error_result(call: ToolCall, error: str) -> dict[str, Any]:
    return _dump(
        Message(
            role="tool",
            tool_call_id=call.id,
            tool_name=call.name,
            is_error=True,
            content=wrap_untrusted("athena:validation", {"error": error}, error=True),
        )
    )


def _validation_text(exc: ValidationError) -> str:
    return "; ".join(f"{'.'.join(map(str, e['loc'])) or 'arguments'}: {e['msg']}" for e in exc.errors())


class Nodes:
    def __init__(self, deps: GraphDeps) -> None:
        self.deps = deps
        self.settings = deps.settings

    # helpers ----------------------------------------------------------------------------------------------
    def _escalation(
        self, state: AthenaState, kind: str, agent: AgentName, reason: str, *, calls: list[ToolCall] | None = None,
        context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        escalation = Escalation(
            id=f"esc_{uuid.uuid4().hex}",
            kind=kind,  # type: ignore[arg-type]
            reason=reason,
            agent=agent,
            tool_calls=calls or [],
            context={
                "task": state["task"],
                "step_count": state["step_count"],
                "step_budget": state["step_budget"],
                **(context or {}),
            },
        )
        return escalation.model_dump(mode="json")

    def _budget_escalation(self, state: AthenaState, agent: AgentName) -> dict[str, Any] | None:
        if state["step_count"] < state["step_budget"]:
            return None
        return self._escalation(
            state,
            "step_limit",
            agent,
            f"The run used its budget of {state['step_budget']} LLM steps before finishing. Approve to grant "
            f"{state['max_steps']} more steps, reject to stop the run.",
        )

    def _call_llm(self, state: AthenaState, agent: AgentName, messages: list[Message], tools: list[Any]) -> CompletionResponse:
        vision = self.deps.vision_for(state["provider"]) if self.deps.vision_for is not None else True
        messages, images = prepare_images(messages, run_id=state["run_id"], vision=vision,
                                          max_images=self.settings.image_max_in_context, load=self.deps.images)
        request = CompletionRequest(
            agent=agent,
            system=prompts.system_prompt(agent, state.get("agent_profile")),
            messages=messages,
            tools=tools,
            max_output_tokens=self.settings.llm_max_output_tokens,
            images=images,
        )
        effort = state.get("reasoning_effort")
        # Without an effort the lookup keeps its one-argument form, which older runs and the test fakes use.
        provider = (self.deps.provider_for(state["provider"]) if effort is None
                    else self.deps.provider_for(state["provider"], effort))
        response = provider.complete(request)
        self.deps.audit(
            state["run_id"],
            f"llm:{provider.name}",
            "llm_call",
            {
                "agent": agent,
                "step": state["step_count"] + 1,
                "provider": response.provider,
                "model": response.model,
                "response_id": response.response_id,
                "stop_reason": response.stop_reason,
                "text": response.text[:4000],
                "tool_calls": [c.model_dump(mode="json") for c in response.tool_calls],
                "usage": response.usage.model_dump(),
                "request_messages": len(messages),
                "images": len(images),
            },
        )
        return response

    def _invalid_turn(
        self, state: AthenaState, agent: AgentName, problem: str, response: CompletionResponse,
        conversation: list[dict[str, Any]], correction: str,
    ) -> dict[str, Any]:
        """Every tool call gets a result (both APIs require it), then the agent may try again."""
        conversation = conversation + [_error_result(call, problem) for call in response.tool_calls]
        if not response.tool_calls:
            conversation.append(_dump(Message(role="user", content=correction)))
        streak = state["invalid_streak"] + 1
        key = "supervisor_messages" if agent == "supervisor" else "agent_messages"
        update: dict[str, Any] = {key: conversation, "invalid_streak": streak, "step_count": state["step_count"] + 1}
        self.deps.audit(state["run_id"], f"agent:{agent}", "invalid_turn", {"problem": problem, "streak": streak})
        if streak >= self.settings.max_invalid_streak:
            update["escalation"] = self._escalation(
                state,
                "invalid_tool_calls",
                agent,
                f"The {agent} produced {streak} invalid turns in a row (last: {problem}). Approve to give it "
                "another turn, reject to stop the run.",
                calls=list(response.tool_calls),
                context={"last_problem": problem, "last_text": response.text[:2000]},
            )
        return update

    # nodes ------------------------------------------------------------------------------------------------
    def supervisor(self, state: AthenaState) -> dict[str, Any]:
        if (escalation := self._budget_escalation(state, "supervisor")) is not None:
            return {"escalation": escalation}
        response = self._call_llm(state, "supervisor", _messages(state["supervisor_messages"]), [DELEGATE, FINISH])
        conversation = state["supervisor_messages"] + [_dump(response.to_message())]

        problem: str | None = None
        args: Any = None
        if response.stop_reason not in ("tool_use", "end_turn"):
            problem = f"the reply was not usable (stop reason: {response.stop_reason})"
        elif len(response.tool_calls) != 1:
            problem = "call exactly one of delegate or finish per turn"
        else:
            call = response.tool_calls[0]
            if call.name not in CONTROL_ARGS:
                problem = f"unknown tool {call.name!r}; the supervisor may only call delegate or finish"
            elif call.arguments_error:
                problem = call.arguments_error
            else:
                try:
                    args = CONTROL_ARGS[call.name].model_validate(call.arguments)
                except ValidationError as exc:
                    problem = _validation_text(exc)
        if problem is not None:
            return self._invalid_turn(
                state, "supervisor", problem, response, conversation, prompts.NO_TOOL_CALL_CORRECTION
            )

        call = response.tool_calls[0]
        update: dict[str, Any] = {
            "supervisor_messages": conversation,
            "step_count": state["step_count"] + 1,
            "invalid_streak": 0,
        }
        if call.name == "finish":
            update["final_answer"] = args.answer
            return update
        delegation = _dump(Message(role="user", content=args.instructions))
        images = latest_images(state["supervisor_messages"])
        if images:  # the specialist sees the requester's latest images with its instructions
            delegation["images"] = images
        update.update(
            active_agent=args.agent,
            delegation_call_id=call.id,
            agent_messages=[delegation],
            pending_tool_calls=[],
            approved_call_ids=[],
        )
        return update

    def researcher(self, state: AthenaState) -> dict[str, Any]:
        return self._specialist(state, "researcher")

    def operator(self, state: AthenaState) -> dict[str, Any]:
        return self._specialist(state, "operator")

    def _specialist(self, state: AthenaState, agent: AgentName) -> dict[str, Any]:
        if (escalation := self._budget_escalation(state, agent)) is not None:
            return {"escalation": escalation}
        allowed = AGENT_TOOLS[agent]
        response = self._call_llm(
            state, agent, _messages(state["agent_messages"]), [TOOLS[name].spec() for name in allowed]
        )
        conversation = state["agent_messages"] + [_dump(response.to_message())]

        if response.stop_reason == "end_turn" and not response.tool_calls:
            report = response.text.strip() or "(the specialist returned an empty report)"
            reply = Message(
                role="tool",
                tool_call_id=state["delegation_call_id"],
                tool_name="delegate",
                content=wrap_untrusted(f"agent:{agent}", report),
            )
            return {
                "agent_messages": conversation,
                "supervisor_messages": state["supervisor_messages"] + [_dump(reply)],
                "active_agent": "supervisor",
                "delegation_call_id": None,
                "step_count": state["step_count"] + 1,
                "invalid_streak": 0,
            }

        problems: list[str] = []
        if response.stop_reason != "tool_use":
            problems.append(f"the reply was not usable (stop reason: {response.stop_reason})")
        for call in response.tool_calls:
            if call.name not in allowed:
                problems.append(f"{call.name!r} is not one of your tools ({', '.join(allowed)})")
            elif call.arguments_error:
                problems.append(f"{call.name}: {call.arguments_error}")
            else:
                try:
                    TOOLS[call.name].args_model.model_validate(call.arguments)
                except ValidationError as exc:
                    problems.append(f"{call.name}: {_validation_text(exc)}")
        if problems:
            return self._invalid_turn(
                state, agent, "; ".join(problems), response, conversation, prompts.INVALID_TURN_CORRECTION
            )

        calls = list(response.tool_calls)
        update: dict[str, Any] = {
            "agent_messages": conversation,
            "pending_tool_calls": [c.model_dump(mode="json") for c in calls],
            "approved_call_ids": [],
            "step_count": state["step_count"] + 1,
            "invalid_streak": 0,
        }
        side_effecting = [c for c in calls if TOOLS[c.name].side_effect]
        if side_effecting:
            count = len(side_effecting)
            update["escalation"] = self._escalation(
                state,
                "tool_approval",
                agent,
                f"The {agent} proposes {count} action{'s' if count != 1 else ''} that change"
                f"{'s' if count == 1 else ''} systems outside the run. Nothing runs until a reviewer approves.",
                calls=side_effecting,
                context={
                    "instructions": state["agent_messages"][0]["content"] if state["agent_messages"] else "",
                    "agent_reasoning": response.text[:2000],
                    "read_only_calls": [c.model_dump(mode="json") for c in calls if not TOOLS[c.name].side_effect],
                    "untrusted_context": [
                        m["content"][:2000] for m in state["supervisor_messages"] if m.get("role") == "tool"
                    ],
                },
            )
        return update

    def tools(self, state: AthenaState) -> dict[str, Any]:
        approved = set(state["approved_call_ids"])
        results: list[dict[str, Any]] = []
        actions = list(state["actions"])
        for raw in state["pending_tool_calls"]:
            call = ToolCall.model_validate(raw)
            tool = TOOLS[call.name]
            if tool.side_effect and call.id not in approved:
                outcome = ToolOutcome(ok=False, error="not executed: no reviewer approval for this call")
            else:
                outcome = self.deps.executor.execute(state["run_id"], call, tool, owner=state.get("owner"))
            self.deps.audit(
                state["run_id"],
                f"tool:{call.name}",
                "tool_result",
                {"tool_call_id": call.id, "ok": outcome.ok, "replayed": outcome.replayed, "error": outcome.error,
                 "result": outcome.result},
            )
            if outcome.ok and tool.side_effect:
                actions.append({"tool": call.name, "arguments": call.arguments, "result": outcome.result})
            content = wrap_untrusted(
                f"tool:{call.name}", outcome.result if outcome.ok else {"error": outcome.error}, error=not outcome.ok
            )
            results.append(
                _dump(Message(role="tool", tool_call_id=call.id, tool_name=call.name, content=content,
                              is_error=not outcome.ok))
            )
        return {
            "agent_messages": state["agent_messages"] + results,
            "pending_tool_calls": [],
            "approved_call_ids": [],
            "actions": actions,
        }

    def human_review(self, state: AthenaState) -> dict[str, Any]:
        escalation = Escalation.model_validate(state["escalation"])
        # Nothing before interrupt() has side effects: this node re-runs from the top on resume.
        decision = interrupt(escalation.model_dump(mode="json"), response_schema=ReviewDecision)
        if not isinstance(decision, ReviewDecision):
            decision = ReviewDecision.model_validate(decision)
        if decision.escalation_id != escalation.id:
            raise ValueError(f"decision for {decision.escalation_id} cannot resume escalation {escalation.id}")

        update: dict[str, Any] = {"escalation": None, "last_decision": decision.model_dump(mode="json")}
        if decision.decision == "reject":
            note = f" Comment: {decision.comment}" if decision.comment else ""
            update.update(
                status="rejected",
                final_answer=f"Stopped: reviewer {decision.reviewer} rejected the {escalation.kind} escalation.{note}",
                pending_tool_calls=[],
                approved_call_ids=[],
            )
            return update
        if escalation.kind == "tool_approval":
            pending = {ToolCall.model_validate(c).signature(): c["id"] for c in state["pending_tool_calls"]}
            # Approval binds to the exact call ids *and* arguments that the reviewer saw.
            update["approved_call_ids"] = [
                pending[c.signature()] for c in escalation.tool_calls if pending.get(c.signature()) == c.id
            ]
        elif escalation.kind == "step_limit":
            update["step_budget"] = state["step_budget"] + state["max_steps"]
        elif escalation.kind == "invalid_tool_calls":
            update["invalid_streak"] = 0
        return update

    def finalize(self, state: AthenaState) -> dict[str, Any]:
        if state["status"] == "rejected":
            return {"status": "rejected"}
        actions = "; ".join(f"{a['tool']} -> {a['result']}" for a in state["actions"]) or "none"
        document = f"Task: {state['task']}\nOutcome: {state['final_answer']}\nActions: {actions}"
        metadata: dict[str, Any] = {
            "run_id": state["run_id"],
            "provider": state["provider"],
            "status": "completed",
            "completed_at": utcnow_iso(),
            "steps": state["step_count"],
        }
        if state.get("owner"):  # Chroma metadata values cannot be None
            metadata["owner"] = state["owner"]
        self.deps.memory.remember_run(state["run_id"], document, metadata)
        return {"status": "completed"}
