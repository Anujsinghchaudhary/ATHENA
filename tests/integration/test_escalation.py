"""Escalation: pause two runs for approval, restart the entire stack, then approve one and reject the other
through the Streamlit UI (which calls the API's decision endpoint) and check each continues accordingly."""

from __future__ import annotations

import os

import pytest
from streamlit.testing.v1 import AppTest

from tests.support import stack
from tests.support.console import open_console
from tests.support.scenario import EXPECTED_LLM_CALLS, TASK

QUESTION = "Should I go ahead and create the ticket and send the notification?"


def decide_in_ui(token: str, run_id: str, decision: str) -> AppTest:
    """Sign in, open the run from the sidebar history, and answer the agent's question with a suggestion chip
    (and the confirmation dialog). The chip's text is recorded as the decision comment."""
    at = open_console(token)
    # The sidebar lists runs waiting for review, then the history by day.
    assert any(c.value.endswith(tuple(f"Needs review · {n}" for n in range(1, 500))) for c in at.sidebar.caption)
    at.button(key=f"hist-{run_id}").click().run()
    assert at.query_params.get("id") == run_id
    # The conversation shows every proposed action with its arguments, then the agent's question.
    shown = [m.value for m in at.markdown]
    assert any("Create ticket" in m for m in shown) and any("Send notification" in m for m in shown)
    assert any(t.value == "incidents" for t in at.text)  # the notification's channel argument
    assert any(t.value == QUESTION for t in at.text)
    assert not [a for a in at.text_area if a.key == "comment"]  # no review card
    at.button(key="review-context").click().run()  # "Show me what you saw"
    assert any(c.value == "Instructions from the supervisor" for c in at.caption)
    at.button(key=decision).click().run()  # opens the confirmation dialog (default preference)
    assert any(b.key == "confirm-decision" for b in at.button)
    at.button(key="confirm-decision").click().run()
    assert not at.exception, at.exception
    expected = "Approved." if decision == "approve" else "Rejected."
    assert any(t.value.startswith(expected) for t in at.toast), [t.value for t in at.toast]
    # The decision now appears in the conversation as the reviewer's message.
    assert any(m.name == "user" for m in at.chat_message[1:])
    return at


def test_paused_runs_survive_a_full_restart_and_follow_the_reviewer_decision(api, reviewer_token, reviewer_name):
    approved = api.create_run(TASK)
    rejected = api.create_run(TASK, provider="anthropic")
    escalations = {}
    for run_id in (approved, rejected):
        detail = api.wait_for(run_id, {"awaiting_approval"})
        escalation = detail["pending_escalation"]
        assert escalation["kind"] == "tool_approval"
        assert [c["name"] for c in escalation["tool_calls"]] == ["create_ticket", "send_notification"]
        assert escalation["context"]["instructions"]
        escalations[run_id] = escalation["id"]

    with stack.db_connect() as db:
        for run_id in (approved, rejected):
            assert stack.count_rows(db, "tickets", run_id) == 0  # nothing runs before approval
            assert stack.count_rows(db, "notifications", run_id) == 0

    # Restart everything: containers and network are recreated; named volumes (Postgres, Redis, Chroma) stay.
    stack.compose("down")
    stack.compose("up", "-d", "--wait")

    fresh = stack.Api(reviewer_token)
    for run_id in (approved, rejected):
        detail = fresh.run(run_id)
        assert detail["status"] == "awaiting_approval"
        assert detail["pending_escalation"]["id"] == escalations[run_id]

    decide_in_ui(reviewer_token, approved, "approve")
    decide_in_ui(reviewer_token, rejected, "reject")

    done_approved = fresh.wait_for(approved, {"completed", "rejected", "failed"})
    done_rejected = fresh.wait_for(rejected, {"completed", "rejected", "failed"})
    assert done_approved["status"] == "completed", done_approved.get("error")
    assert done_rejected["status"] == "rejected", done_rejected.get("error")
    assert "No, don't do that" in done_rejected["final_answer"]  # the chip text is the comment
    assert done_approved["step_count"] == EXPECTED_LLM_CALLS

    with stack.db_connect() as db:
        assert stack.count_rows(db, "tickets", approved) == 1
        assert stack.count_rows(db, "notifications", approved) == 1
        assert stack.count_rows(db, "tickets", rejected) == 0
        assert stack.count_rows(db, "notifications", rejected) == 0
        # The rejected run made no further LLM calls after the decision.
        rejected_events = [e["event"] for e in stack.events(db, rejected)]
        assert rejected_events.count("llm_call") == 5
        for run_id, decision in ((approved, "approve"), (rejected, "reject")):
            decided = [e for e in stack.events(db, run_id) if e["event"] == "approval_decided"]
            assert len(decided) == 1
            assert decided[0]["actor"] == f"reviewer:{reviewer_name}"
            assert decided[0]["data"]["decision"] == decision

    # A decision applies once: a second one for the same escalation is refused.
    again = fresh.decide(approved, escalations[approved], "reject")
    assert again.status_code == 409


@pytest.mark.parametrize("header", [None, "Bearer not-a-real-token"])
def test_decisions_require_authentication(running_stack, header):
    import httpx2

    headers = {"Authorization": header} if header else {}
    response = httpx2.post(
        f"{stack.api_url()}/runs/00000000-0000-0000-0000-000000000000/decision",
        json={"escalation_id": "esc_x", "decision": "approve"},
        headers=headers,
        timeout=10,
    )
    assert response.status_code == 401


def test_others_cannot_decide_a_run(api, requester_token):
    run_id = api.create_run(TASK)
    escalation = api.wait_for(run_id, {"awaiting_approval"})["pending_escalation"]
    requester = stack.Api(requester_token)
    # 404, not 403: a run you may not see does not reveal that it exists.
    assert requester.decide(run_id, escalation["id"], "approve").status_code == 404
    assert requester.client.get(f"/runs/{run_id}").status_code == 404
    assert api.decide(run_id, "esc_stale", "approve").status_code == 409  # wrong escalation id
    assert api.decide(run_id, escalation["id"], "reject", "cleanup").status_code == 202
    assert api.wait_for(run_id, {"rejected"})["status"] == "rejected"


def test_run_creation_is_idempotent(api):
    key = f"pytest-{os.urandom(6).hex()}"
    first = api.create_run(TASK, idempotency_key=key)
    second = api.create_run(TASK, idempotency_key=key)
    assert first == second
    escalation = api.wait_for(first, {"awaiting_approval"})["pending_escalation"]
    assert api.decide(first, escalation["id"], "reject", "test cleanup").status_code == 202
