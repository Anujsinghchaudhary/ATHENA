"""What ATHENA says when a run pauses for review, and the replies it suggests.

The review reads as a chat turn: one question from the agent, then suggestion chips the user taps to answer. The
wording comes from the paused run itself (the escalation kind, the proposed actions and the step budget), so it
works in replay mode with no extra model call.

Tool names come from model output, so only known tools are named; anything else is "the proposed action".
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

Decision = Literal["approve", "reject"]

# How each tool reads inside a sentence ("Should I create the ticket?").
ACTION_PHRASES = {
    "create_ticket": "create the ticket",
    "send_notification": "send the notification",
    "search_knowledge_base": "search the knowledge base",
    "search_memory": "search past runs",
}
UNKNOWN_ACTION = "run the proposed action"


@dataclass(frozen=True)
class Suggestion:
    key: str  # widget key; "approve" and "reject" decide the run
    label: str
    decision: Decision | None = None


@dataclass(frozen=True)
class ReviewPrompt:
    question: str
    suggestions: tuple[Suggestion, ...]
    chat_placeholder: str = "Or tell ATHENA what to do instead"


def _join(phrases: list[str]) -> str:
    if len(phrases) <= 1:
        return "".join(phrases)
    return f"{', '.join(phrases[:-1])} and {phrases[-1]}"


def action_phrase(tool_calls: list[dict[str, Any]]) -> str:
    """'create the ticket and send the notification'; duplicates and unknown tools collapse."""
    phrases: list[str] = []
    for call in tool_calls:
        phrase = ACTION_PHRASES.get(str(call.get("name", "")), UNKNOWN_ACTION)
        if phrase not in phrases:
            phrases.append(phrase)
    return _join(phrases) or UNKNOWN_ACTION


def _budget(escalation: dict[str, Any]) -> int | None:
    value = (escalation.get("context") or {}).get("step_budget")
    return value if isinstance(value, int) and value > 0 else None


def prompt_for(escalation: dict[str, Any]) -> ReviewPrompt:
    """The agent's question and the chips for a pending escalation."""
    kind = escalation.get("kind")
    see = Suggestion("review-context", "Show me what you saw")
    if kind == "tool_approval":
        action = action_phrase(escalation.get("tool_calls") or [])
        return ReviewPrompt(
            question=f"Should I go ahead and {action}?",
            suggestions=(
                Suggestion("approve", f"Yes, {action}", "approve"),
                Suggestion("reject", "No, don't do that", "reject"),
                see,
            ),
        )
    if kind == "step_limit":
        budget = _budget(escalation)
        used = f"I've used all {budget} steps I was given" if budget else "I've used all the steps I was given"
        return ReviewPrompt(
            question=f"{used} and I'm not done yet. Should I keep going?",
            suggestions=(
                Suggestion("approve", "Keep going", "approve"),
                Suggestion("reject", "Stop here", "reject"),
                see,
            ),
        )
    if kind == "invalid_tool_calls":
        return ReviewPrompt(
            question="My last few tool calls weren't valid, so I stopped. Should I try again?",
            suggestions=(
                Suggestion("approve", "Try again", "approve"),
                Suggestion("reject", "Stop the run", "reject"),
                see,
            ),
        )
    return ReviewPrompt(
        question="I need your go-ahead before I continue.",
        suggestions=(
            Suggestion("approve", "Go ahead", "approve"),
            Suggestion("reject", "Stop the run", "reject"),
            see,
        ),
    )
