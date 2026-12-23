"""Tracing reaches Jaeger for every LLM call, tool call and transition; the tool ledger survives concurrency."""

from __future__ import annotations

import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2

from athena.config import Settings
from athena.db import create_pool
from athena.models import ToolCall
from athena.tools import PostgresToolExecutor
from athena.tools.definitions import CreateTicket
from tests.support import stack
from tests.support.scenario import EXPECTED_LLM_CALLS, TASK, FakeSearch


def _attributes(span: dict[str, Any]) -> dict[str, Any]:
    """OTLP JSON attribute list -> dict (int64 values arrive as strings)."""
    out: dict[str, Any] = {}
    for attribute in span.get("attributes", []):
        kind, value = next(iter(attribute["value"].items()))
        out[attribute["key"]] = int(value) if kind == "intValue" else value
    return out


def _spans(run_id: str) -> list[dict[str, Any]]:
    """Spans of one run from Jaeger's API v3 (OTLP JSON), filtered by the athena.run_id attribute."""
    now = datetime.now(UTC)
    response = httpx2.get(
        f"{stack.jaeger_url()}/api/v3/traces",
        params={
            "query.service_name": "athena-worker",
            "query.start_time_min": (now - timedelta(minutes=30)).isoformat().replace("+00:00", "Z"),
            "query.start_time_max": (now + timedelta(minutes=1)).isoformat().replace("+00:00", "Z"),
            "query.search_depth": 500,
        },
        timeout=20,
    )
    if response.status_code == 404:
        return []
    response.raise_for_status()
    spans = [
        {"name": span["name"], "attributes": _attributes(span)}
        for resource in response.json()["result"]["resourceSpans"]
        for scope in resource["scopeSpans"]
        for span in scope["spans"]
    ]
    return [s for s in spans if s["attributes"].get("athena.run_id") == run_id]


def test_every_llm_call_tool_call_and_transition_is_traced(api):
    run_id = api.create_run(TASK)
    escalation = api.wait_for(run_id, {"awaiting_approval"})["pending_escalation"]
    api.decide(run_id, escalation["id"], "approve")
    api.wait_for(run_id, {"completed"})

    def complete_trace():
        spans = _spans(run_id)
        names = [s["name"] for s in spans]
        llm = [n for n in names if n.startswith("gen_ai.chat")]
        return spans if len(llm) >= EXPECTED_LLM_CALLS and "athena.node.finalize" in names else None

    spans = stack.wait_until(complete_trace, timeout=60, interval=2, what="spans in Jaeger")
    names = [s["name"] for s in spans]
    assert sum(n.startswith("gen_ai.chat") for n in names) == EXPECTED_LLM_CALLS
    assert sorted(n for n in names if n.startswith("athena.tool.")) == sorted(
        ["athena.tool.search_knowledge_base", "athena.tool.search_memory", "athena.tool.create_ticket",
         "athena.tool.send_notification"]
    )
    for node in ("supervisor", "researcher", "operator", "tools", "human_review", "finalize"):
        assert f"athena.node.{node}" in names
    transitions = {
        (s["attributes"]["athena.from"], s["attributes"]["athena.to"])
        for s in spans if s["name"] == "athena.transition"
    }
    assert {("supervisor", "researcher"), ("researcher", "tools"), ("operator", "human_review"),
            ("human_review", "tools"), ("supervisor", "finalize")} <= transitions
    llm = [s["attributes"] for s in spans if s["name"].startswith("gen_ai.chat")]
    assert all(a["gen_ai.provider.name"] == "openai" and a["gen_ai.usage.input_tokens"] > 0 for a in llm)
    assert {a["athena.agent"] for a in llm} == {"supervisor", "researcher", "operator"}


class _SlowTicket(CreateTicket):
    """create_ticket that holds its transaction open, so a duplicate arrives while the first is in flight."""

    def run(self, args, ctx):
        result = super().run(args, ctx)
        time.sleep(1.5)
        return result


def test_concurrent_duplicate_tool_calls_execute_once(api, db):
    run_id = api.create_run("ledger concurrency test: " + uuid.uuid4().hex)  # unrecorded task: the run fails fast
    settings = Settings(database_url=stack.database_url())
    pool = create_pool(settings, max_size=4, name="pytest-ledger")
    try:
        executor = PostgresToolExecutor(pool=pool, search=FakeSearch(), settings=settings)
        call = ToolCall(id=f"call_{uuid.uuid4().hex[:8]}", name="create_ticket", arguments={
            "title": "Concurrency check", "description": "Two workers execute the same call.",
            "severity": "low", "service": "platform"})
        outcomes = []
        threads = [threading.Thread(target=lambda: outcomes.append(executor.execute(run_id, call, _SlowTicket())))
                   for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    finally:
        pool.close()

    assert sorted(o.replayed for o in outcomes) == [False, True]
    assert outcomes[0].result == outcomes[1].result
    row = stack.ledger(db, run_id)["create_ticket"]
    assert (row["executions"], row["replays"]) == (1, 1)
    assert stack.count_rows(db, "tickets", run_id) == 1
