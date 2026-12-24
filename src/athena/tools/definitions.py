"""The tools agents may call, and the supervisor's control tools."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import Field

from athena.models import ToolSpec
from athena.tools.base import StrictArgs, Tool, ToolContext, provider_schema

Severity = Literal["low", "medium", "high", "critical"]
Service = Literal["checkout", "payments", "search", "accounts", "platform"]
Channel = Literal["incidents", "oncall", "support"]


class SearchQueryArgs(StrictArgs):
    query: str = Field(min_length=3, max_length=300, description="Natural-language search query.")


class SearchKnowledgeBase(Tool):
    name = "search_knowledge_base"
    description = (
        "Search the internal runbooks and operating policies. Read-only. Returns the most relevant documents "
        "with an excerpt each."
    )
    args_model = SearchQueryArgs
    side_effect = False

    def run(self, args: SearchQueryArgs, ctx: ToolContext) -> dict[str, Any]:
        return {"results": ctx.search.search_knowledge(args.query)}


class SearchMemory(Tool):
    name = "search_memory"
    description = (
        "Search summaries of earlier completed ATHENA runs (past incidents and what was done). Read-only."
    )
    args_model = SearchQueryArgs
    side_effect = False

    def run(self, args: SearchQueryArgs, ctx: ToolContext) -> dict[str, Any]:
        return {"results": ctx.search.search_memory(args.query, owner=ctx.owner)}


class CreateTicketArgs(StrictArgs):
    title: str = Field(min_length=5, max_length=120, description="One-line summary of the problem.")
    description: str = Field(
        min_length=10, max_length=2000, description="What is happening, impact, and the evidence found."
    )
    severity: Severity = Field(description="Incident severity.")
    service: Service = Field(description="Owning service team.")


class CreateTicket(Tool):
    name = "create_ticket"
    description = "Open a ticket for the owning service team. Side effect: requires human approval."
    args_model = CreateTicketArgs
    side_effect = True

    def run(self, args: CreateTicketArgs, ctx: ToolContext) -> dict[str, Any]:
        return ctx.store.create_ticket(
            title=args.title, description=args.description, severity=args.severity, service=args.service
        )


class SendNotificationArgs(StrictArgs):
    channel: Channel = Field(description="Internal channel to post to. Only these channels exist.")
    message: str = Field(min_length=10, max_length=1000, description="Message text.")


class SendNotification(Tool):
    name = "send_notification"
    description = (
        "Post a message to an internal channel (queued in the notifications outbox). Side effect: requires "
        "human approval."
    )
    args_model = SendNotificationArgs
    side_effect = True

    def run(self, args: SendNotificationArgs, ctx: ToolContext) -> dict[str, Any]:
        return ctx.store.queue_notification(channel=args.channel, message=args.message)


# Control tools. The graph handles these itself; they never reach the tool executor.
class DelegateArgs(StrictArgs):
    agent: Literal["researcher", "operator"] = Field(
        description="researcher gathers facts (read-only). operator creates tickets and sends notifications."
    )
    instructions: str = Field(min_length=10, max_length=2000, description="What the specialist should do.")


class FinishArgs(StrictArgs):
    answer: str = Field(min_length=1, max_length=4000, description="Final answer for the requester.")


DELEGATE = ToolSpec(
    name="delegate",
    description="Hand the next step to one specialist. Its report comes back as this call's result.",
    parameters=provider_schema(DelegateArgs),
)
FINISH = ToolSpec(
    name="finish",
    description="End the run with the final answer for the requester.",
    parameters=provider_schema(FinishArgs),
)
CONTROL_ARGS: dict[str, type[StrictArgs]] = {"delegate": DelegateArgs, "finish": FinishArgs}

TOOLS: dict[str, Tool] = {
    tool.name: tool for tool in (SearchKnowledgeBase(), SearchMemory(), CreateTicket(), SendNotification())
}

# Least privilege: each agent sees and may call only these tools.
AGENT_TOOLS: dict[str, tuple[str, ...]] = {
    "researcher": ("search_knowledge_base", "search_memory"),
    "operator": ("create_ticket", "send_notification"),
}
