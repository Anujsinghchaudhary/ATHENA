"""The review as a chat turn: the agent's question and the suggested answers for each kind of pause."""

from __future__ import annotations

from athena.ui import review


def keys(prompt: review.ReviewPrompt) -> list[str]:
    return [s.key for s in prompt.suggestions]


def test_tool_approval_names_the_proposed_actions():
    prompt = review.prompt_for({
        "kind": "tool_approval",
        "tool_calls": [{"name": "create_ticket"}, {"name": "send_notification"}],
    })
    assert prompt.question == "Should I go ahead and create the ticket and send the notification?"
    assert [(s.label, s.decision) for s in prompt.suggestions] == [
        ("Yes, create the ticket and send the notification", "approve"),
        ("No, don't do that", "reject"),
        ("Show me what you saw", None),
    ]


def test_unknown_and_repeated_tools_are_not_echoed():
    prompt = review.prompt_for({
        "kind": "tool_approval",
        "tool_calls": [{"name": "rm -rf /"}, {"name": "drop_tables"}, {"name": "create_ticket"}],
    })
    assert prompt.question == "Should I go ahead and run the proposed action and create the ticket?"
    assert "rm -rf" not in prompt.suggestions[0].label


def test_three_actions_read_as_a_list():
    calls = [{"name": "search_memory"}, {"name": "create_ticket"}, {"name": "send_notification"}]
    assert review.action_phrase(calls) == "search past runs, create the ticket and send the notification"
    assert review.action_phrase([]) == review.UNKNOWN_ACTION


def test_step_limit_mentions_the_budget_when_known():
    prompt = review.prompt_for({"kind": "step_limit", "context": {"step_budget": 12}})
    assert prompt.question.startswith("I've used all 12 steps")
    assert [s.label for s in prompt.suggestions[:2]] == ["Keep going", "Stop here"]
    unknown = review.prompt_for({"kind": "step_limit", "context": {"step_budget": "12"}})
    assert unknown.question.startswith("I've used all the steps")


def test_invalid_tool_calls_offers_a_retry():
    prompt = review.prompt_for({"kind": "invalid_tool_calls"})
    assert "weren't valid" in prompt.question
    assert [(s.label, s.decision) for s in prompt.suggestions[:2]] == [("Try again", "approve"),
                                                                       ("Stop the run", "reject")]


def test_every_kind_offers_approve_reject_and_context():
    for kind in ("tool_approval", "step_limit", "invalid_tool_calls", "something_new"):
        prompt = review.prompt_for({"kind": kind})
        assert keys(prompt) == ["approve", "reject", "review-context"]
        assert prompt.question
        assert prompt.chat_placeholder
