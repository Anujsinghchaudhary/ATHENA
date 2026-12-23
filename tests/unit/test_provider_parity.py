"""Provider parity: the recorded scenario yields the same normalized tool-call sequence through both adapters.

Each run uses the real adapter and SDK; vcrpy serves the provider's recorded HTTP responses (OpenAI Responses
API objects vs Anthropic Messages API content blocks), so the comparison exercises the normalization code.
"""

from __future__ import annotations

import pytest

from athena.models import canonical_json
from tests.support.harness import replay_settings, run_scenario
from tests.support.scenario import EXPECTED_LLM_CALLS, EXPECTED_TOOL_CALLS, FINAL_ANSWER


@pytest.fixture(scope="module")
def results():
    settings = replay_settings()
    return {name: run_scenario(name, settings) for name in ("openai", "anthropic")}


def test_both_providers_produce_the_same_tool_call_sequence(results):
    openai_calls = results["openai"].tool_calls()
    anthropic_calls = results["anthropic"].tool_calls()
    assert openai_calls == anthropic_calls
    assert openai_calls == EXPECTED_TOOL_CALLS


def test_tool_call_ids_differ_but_are_normalized(results):
    openai_ids = [c.id for _, r in results["openai"].provider.responses for c in r.tool_calls]
    anthropic_ids = [c.id for _, r in results["anthropic"].provider.responses for c in r.tool_calls]
    assert all(i.startswith("call_") for i in openai_ids)
    assert all(i.startswith("toolu_") for i in anthropic_ids)


@pytest.mark.parametrize("provider", ["openai", "anthropic"])
def test_run_outcome(results, provider):
    result = results[provider]
    assert result.values["status"] == "completed"
    assert result.values["final_answer"] == FINAL_ANSWER
    assert result.values["step_count"] == EXPECTED_LLM_CALLS
    assert len(result.provider.responses) == EXPECTED_LLM_CALLS
    # exactly one approval, covering exactly the two side-effecting calls
    assert [e["kind"] for e in result.escalations] == ["tool_approval"]
    assert [c["name"] for c in result.escalations[0]["tool_calls"]] == ["create_ticket", "send_notification"]
    assert len(result.executor.store.tickets) == 1
    assert len(result.executor.store.notifications) == 1
    assert len(result.memory.documents) == 1  # completed runs are written to long-term memory


def test_escalation_payloads_match_across_providers(results):
    def signature(result):
        return [canonical_json([c["name"], c["arguments"]]) for c in result.escalations[0]["tool_calls"]]

    assert signature(results["openai"]) == signature(results["anthropic"])


def test_provider_specific_items_are_kept_for_replay(results):
    """Encrypted reasoning (OpenAI) and signed thinking blocks (Anthropic) are round-tripped verbatim."""
    openai_items = [i["type"] for _, r in results["openai"].provider.responses for i in r.provider_items]
    anthropic_items = [i["type"] for _, r in results["anthropic"].provider.responses for i in r.provider_items]
    assert "reasoning" in openai_items
    assert "thinking" in anthropic_items
