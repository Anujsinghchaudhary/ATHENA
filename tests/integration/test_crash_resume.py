"""Crash-resume: kill the Celery worker mid-run, restart it, and check the run resumes from the last checkpoint
without executing any tool twice.

The worker is restarted with a fault hook that pauses right after ``create_ticket`` commits its side effect and
before LangGraph checkpoints the step: the moment where a naive retry would open a second ticket. The test
SIGKILLs the worker container during that pause (no graceful shutdown, so nothing is requeued), then starts a
clean worker.
"""

from __future__ import annotations

from tests.support import stack
from tests.support.scenario import EXPECTED_LLM_CALLS, TASK


def test_killed_worker_resumes_from_last_checkpoint_without_repeating_tools(api, db):
    stack.compose("up", "-d", "--wait", "worker", env={"ATHENA_FAULT_HOLD_AFTER_TOOL": "create_ticket"})
    try:
        run_id = api.create_run(TASK)
        escalation = api.wait_for(run_id, {"awaiting_approval"})["pending_escalation"]
        assert api.decide(run_id, escalation["id"], "approve").status_code == 202

        # The worker executes create_ticket, commits, and then holds before the checkpoint.
        stack.wait_until(
            lambda: stack.ledger(db, run_id).get("create_ticket", {}).get("status") == "succeeded",
            timeout=60,
            what="create_ticket to commit",
        )
        assert "send_notification" not in stack.ledger(db, run_id)
        assert stack.count_rows(db, "tickets", run_id) == 1
        before = stack.checkpoints(db, run_id)
        last_before = before[-1]["checkpoint_id"]
        llm_calls_before = sum(1 for e in stack.events(db, run_id) if e["event"] == "llm_call")
        assert api.run(run_id)["status"] == "running"

        stack.compose("kill", "-s", "SIGKILL", "worker")
    finally:
        # A clean worker (hook disabled). Its start-up scan re-enqueues the orphaned run.
        stack.compose("up", "-d", "--wait", "worker", env={"ATHENA_FAULT_HOLD_AFTER_TOOL": ""})

    final = api.wait_for(run_id, {"completed", "failed", "rejected"}, timeout=180)
    assert final["status"] == "completed", final.get("error")

    # No tool executed twice: each call committed exactly once, and the resumed tools node got create_ticket's
    # result from the ledger instead of running it again.
    ledger = stack.ledger(db, run_id)
    assert set(ledger) == {"search_knowledge_base", "search_memory", "create_ticket", "send_notification"}
    assert {name: row["executions"] for name, row in ledger.items()} == dict.fromkeys(ledger, 1)
    assert ledger["create_ticket"]["replays"] >= 1
    assert stack.count_rows(db, "tickets", run_id) == 1
    assert stack.count_rows(db, "notifications", run_id) == 1

    # Resumed from the last checkpoint written before the crash, not from the start.
    after = stack.checkpoints(db, run_id)
    new = [c for c in after if c["checkpoint_id"] not in {b["checkpoint_id"] for b in before}]
    assert new, "no checkpoints were written after the restart"
    assert new[0]["parent_checkpoint_id"] == last_before
    assert after[: len(before)] == before  # history before the crash is untouched

    # Steps completed before the crash were not redone: every recorded LLM step ran exactly once.
    event_log = stack.events(db, run_id)
    llm_calls = [e for e in event_log if e["event"] == "llm_call"]
    assert llm_calls_before == 5
    assert len(llm_calls) == EXPECTED_LLM_CALLS
    names = [e["event"] for e in event_log]
    assert "run_recovery_enqueued" in names
    resumed = [e["data"] for e in event_log if e["event"] == "run_resumed"]
    assert resumed and resumed[0]["from_checkpoint"] == last_before
    assert resumed[0]["next"] == ["tools"]
