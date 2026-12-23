"""The live agent mind map: who is working now, on what, the estimated time of completion, and safe SVG output."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from athena.ui import mindmap

T0 = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)
TASK = "EU checkout is failing with payment timeouts. Find out why and open a ticket."
RESEARCH = "Find the runbook guidance and any past incidents for EU checkout payment timeouts."
OPERATE = "Open a high-severity ticket for the payments service and post a summary to the incidents channel."
REASON = "The operator proposes 2 actions that change systems outside the run. Nothing runs until approved."


def ev(seconds: int, event: str, actor: str = "worker", **data: Any) -> dict[str, Any]:
    return {"id": seconds, "ts": (T0 + timedelta(seconds=seconds)).isoformat(), "actor": actor, "event": event,
            "data": data}


def llm(seconds: int, agent: str, *calls: tuple[str, dict[str, Any]], text: str = "") -> dict[str, Any]:
    tool_calls = [{"id": f"call-{seconds}-{i}", "name": name, "arguments": args} for i, (name, args) in enumerate(calls)]
    return ev(seconds, "llm_call", "llm:anthropic", agent=agent, step=1, text=text, tool_calls=tool_calls)


def tool(seconds: int, name: str) -> dict[str, Any]:
    return ev(seconds, "tool_result", f"tool:{name}", tool_call_id="x", ok=True, replayed=False, error=None)


# The recorded scenario (tests/support/scenario.py) as audit events, with a 100 s wait for the review.
SCENARIO = [
    ev(0, "run_created", "user:alice", provider="anthropic"),
    ev(1, "run_started", trigger="start"),
    llm(5, "supervisor", ("delegate", {"agent": "researcher", "instructions": RESEARCH})),
    llm(10, "researcher", ("search_knowledge_base", {"query": "q"}), ("search_memory", {"query": "q"})),
    tool(11, "search_knowledge_base"),
    tool(12, "search_memory"),
    llm(18, "researcher", text="Findings: runbook RB-PAY-007."),
    llm(24, "supervisor", ("delegate", {"agent": "operator", "instructions": OPERATE})),
    llm(30, "operator", ("create_ticket", {"title": "t"}), ("send_notification", {"channel": "incidents"})),
    ev(31, "approval_requested", id="esc-1", kind="tool_approval", agent="operator", reason=REASON, tool_calls=[]),
    ev(131, "approval_decided", "reviewer:bob", escalation_id="esc-1", decision="approve", comment="", kind="tool_approval"),
    ev(132, "decision_applied", escalation_id="esc-1", decision="approve"),
    tool(133, "create_ticket"),
    tool(134, "send_notification"),
    llm(138, "operator", text="Opened the ticket."),
    llm(144, "supervisor", ("finish", {"answer": "Done."})),
    ev(145, "run_completed", final_answer="Done."),
]
AFTER = {name: i + 1 for i, name in enumerate(
    ["created", "started", "delegate_researcher", "research_calls", "kb_result", "memory_result", "research_report",
     "delegate_operator", "operator_calls", "approval_requested", "approved", "applied", "ticket", "notification",
     "operator_report", "finish", "completed"]
)}


def detail(events: list[dict[str, Any]], status: str, *, step_count: int | None = None, max_steps: int = 12,
           task: str = TASK, pending: dict[str, Any] | None = None) -> dict[str, Any]:
    calls = sum(1 for e in events if e["event"] == "llm_call")
    return {"id": "run-1", "task": task, "status": status, "step_count": calls if step_count is None else step_count,
            "max_steps": max_steps, "created_at": T0.isoformat(), "pending_escalation": pending, "events": events}


def at(phase: str, status: str = "running", **kwargs: Any) -> tuple[dict[str, Any], datetime]:
    events = SCENARIO[: AFTER[phase]]
    return detail(events, status, **kwargs), datetime.fromisoformat(events[-1]["ts"]) + timedelta(seconds=1)


def build(phase: str, status: str = "running", **kwargs: Any) -> mindmap.AgentMap:
    run, now = at(phase, status, **kwargs)
    return mindmap.build_map(run, now)


def states(agent_map: mindmap.AgentMap) -> dict[str, str]:
    return {n.key: n.state for n in agent_map.nodes}


# Phases ------------------------------------------------------------------------------------------------
def test_the_map_has_every_node_in_order():
    agent_map = build("created", "queued")
    assert [n.key for n in agent_map.nodes] == ["task", "supervisor", "researcher", "operator", "tools",
                                                 "human_review", "finalize"]
    assert [n.label for n in agent_map.nodes][1:] == ["Supervisor", "Researcher", "Operator", "Tools",
                                                      "Human review", "Finalize"]
    assert agent_map.node("task").task == TASK


def test_a_queued_run_shows_the_supervisor_next():
    agent_map = build("created", "queued")
    assert agent_map.active_key == "supervisor"
    assert agent_map.headline.startswith("Queued")


def test_the_supervisor_plans_the_run_task_first():
    agent_map = build("started")
    assert agent_map.active_key == "supervisor"
    assert agent_map.node("supervisor").task == TASK
    assert agent_map.headline == f"Supervisor is working: {TASK}"


def test_a_delegation_makes_the_researcher_work_on_the_instructions():
    agent_map = build("delegate_researcher")
    assert agent_map.active_key == "researcher"
    assert agent_map.node("researcher").task == RESEARCH
    assert states(agent_map)["supervisor"] == "done"
    assert states(agent_map)["operator"] == "idle"


def test_tool_calls_make_tools_work_with_readable_labels():
    agent_map = build("research_calls")
    assert agent_map.active_key == "tools"
    assert agent_map.via == "researcher"
    assert agent_map.node("tools").task == "Search knowledge base, Search memory"
    assert "search_memory" not in agent_map.node("tools").task
    assert states(agent_map)["researcher"] == "done"


def test_a_tool_result_hands_back_to_the_calling_specialist():
    agent_map = build("kb_result")
    assert agent_map.active_key == "researcher"
    assert states(agent_map)["tools"] == "done"


def test_a_report_goes_back_to_the_supervisor():
    agent_map = build("research_report")
    assert agent_map.active_key == "supervisor"
    assert states(agent_map)["researcher"] == "done"


def test_awaiting_approval_waits_for_human_review_with_a_fixed_label():
    pending = SCENARIO[AFTER["approval_requested"] - 1]["data"]
    agent_map = build("approval_requested", "awaiting_approval", pending=pending)
    assert agent_map.active_key == "human_review"
    node = agent_map.node("human_review")
    assert (node.state, node.task) == ("waiting", "Actions need approval")
    assert "Human review" in agent_map.headline
    assert REASON not in mindmap.render_svg(agent_map)  # model-written reason never shown


def test_proposed_actions_are_not_done_while_waiting_for_review():
    agent_map = build("approval_requested", "awaiting_approval")
    tools = agent_map.node("tools")
    assert (tools.state, tools.tag, tools.task) == ("idle", "Proposed", "Create ticket, Send notification")
    svg = mindmap.render_svg(agent_map)
    assert 'class="mm-node mm-idle" data-node="tools"' in svg
    assert ">Proposed</text>" in svg and "✓ Done" not in svg.split('data-node="tools"')[1].split("</g>")[0]


def test_tools_are_done_once_the_approved_actions_ran():
    agent_map = build("ticket")
    assert agent_map.active_key == "operator"
    tools = agent_map.node("tools")
    assert (tools.state, tools.tag, tools.task) == ("done", "", "Create ticket, Send notification")


def test_rejected_actions_are_shown_as_not_run():
    events = [*SCENARIO[: AFTER["approval_requested"]],
              ev(60, "approval_decided", "reviewer:bob", decision="reject", kind="tool_approval"),
              ev(61, "decision_applied", decision="reject"), ev(62, "run_rejected", final_answer=None)]
    tools = mindmap.build_map(detail(events, "rejected"), T0 + timedelta(seconds=63)).node("tools")
    assert (tools.state, tools.tag, tools.task) == ("idle", "Not run", "Create ticket, Send notification")


def test_awaiting_approval_without_the_event_uses_the_pending_escalation():
    run, now = at("operator_calls", "awaiting_approval", pending={"id": "e", "kind": "step_limit", "agent": "operator"})
    agent_map = mindmap.build_map(run, now)
    assert agent_map.node("human_review").state == "waiting"
    assert agent_map.node("human_review").task == "Step budget used up"


def test_approving_actions_runs_the_tools():
    agent_map = build("approved", "queued")
    assert agent_map.active_key == "tools"
    assert agent_map.via == "operator"
    assert states(agent_map)["human_review"] == "done"


def test_approving_a_step_limit_hands_back_to_the_agent():
    events = [*SCENARIO[:2], ev(5, "approval_requested", kind="step_limit", agent="researcher"),
              ev(9, "approval_decided", "reviewer:bob", decision="approve", kind="step_limit")]
    agent_map = mindmap.build_map(detail(events, "queued"), T0 + timedelta(seconds=10))
    assert agent_map.active_key == "researcher"


def test_finish_activates_finalize():
    agent_map = build("finish")
    assert agent_map.active_key == "finalize"
    assert states(agent_map)["supervisor"] == "done"


def test_a_completed_run_marks_every_visited_node_done():
    agent_map = build("completed", "completed")
    assert agent_map.active_key is None
    assert {k: s for k, s in states(agent_map).items() if k != "task"} == dict.fromkeys(
        ["supervisor", "researcher", "operator", "tools", "human_review", "finalize"], "done")
    assert agent_map.headline.startswith("Completed")
    assert agent_map.node("finalize").task == "Wrote the final answer"


def test_a_rejected_run_stops_at_human_review():
    events = [*SCENARIO[: AFTER["approval_requested"]],
              ev(60, "approval_decided", "reviewer:bob", decision="reject", kind="tool_approval"),
              ev(61, "decision_applied", decision="reject"), ev(62, "run_rejected", final_answer=None)]
    agent_map = mindmap.build_map(detail(events, "rejected"), T0 + timedelta(seconds=63))
    assert agent_map.active_key is None
    assert agent_map.node("human_review").state == "failed"
    assert "rejected" in agent_map.headline
    assert agent_map.eta.label == "Stopped"


def test_a_failed_run_marks_the_working_node_failed():
    events = [*SCENARIO[:2], ev(3, "run_failed", error="ValueError: no recorded interaction matches")]
    agent_map = mindmap.build_map(detail(events, "failed"), T0 + timedelta(seconds=4))
    assert agent_map.active_key is None
    assert agent_map.node("supervisor").state == "failed"
    assert agent_map.headline.startswith("Failed")
    assert agent_map.eta.label == "Failed"


def test_an_invalid_turn_keeps_the_agent_working():
    events = [*SCENARIO[: AFTER["delegate_researcher"]], llm(8, "researcher", ("drop_tables", {})),
              ev(9, "invalid_turn", "agent:researcher", problem="'drop_tables' is not one of your tools", streak=1)]
    agent_map = mindmap.build_map(detail(events, "running"), T0 + timedelta(seconds=10))
    assert agent_map.active_key == "researcher"


def test_unknown_agent_and_tool_names_never_appear():
    events = [*SCENARIO[:2],
              llm(3, "supervisor", ("delegate", {"agent": "evil_agent", "instructions": "x"})),
              llm(4, "mallory_agent", ("delegate", {"agent": "researcher", "instructions": "y"})),
              ev(5, "invalid_turn", "agent:mallory_agent", problem="p", streak=1),
              llm(6, "supervisor", ("delegate", {"agent": "researcher", "instructions": RESEARCH})),
              llm(7, "researcher", ("rm_rf_everything", {}))]
    agent_map = mindmap.build_map(detail(events, "running"), T0 + timedelta(seconds=8))
    assert agent_map.active_key == "tools"
    assert agent_map.node("tools").task == "Unknown tool"
    text = " ".join([agent_map.headline, *(f"{n.label} {n.task}" for n in agent_map.nodes),
                     mindmap.render_svg(agent_map)])
    for name in ("evil_agent", "mallory_agent", "rm_rf_everything"):
        assert name not in text


# ETA ---------------------------------------------------------------------------------------------------
def test_eta_uses_the_default_pace_before_the_first_llm_call():
    agent_map = build("started")
    expected = mindmap.TYPICAL_LLM_CALLS * mindmap.DEFAULT_SECONDS_PER_STEP - 1  # 1 s since the last event
    assert agent_map.eta.seconds_left == expected
    assert agent_map.eta.label == f"About {expected} s left"
    assert agent_map.eta.finish_at == T0 + timedelta(seconds=2 + expected)
    assert str(mindmap.DEFAULT_SECONDS_PER_STEP) in agent_map.eta.basis


def test_eta_pace_excludes_the_review_wait():
    agent_map = build("operator_report")  # 6 calls in 137 s, 100 of them waiting for the review
    assert agent_map.eta.remaining_calls == 1
    assert agent_map.eta.seconds_left == round(37 / 6 - 1)
    assert agent_map.eta.label == "About 5 s left"


def test_eta_never_expects_more_calls_than_the_step_budget_allows():
    agent_map = build("delegate_researcher", step_count=11, max_steps=12)
    assert agent_map.eta.remaining_calls == 1


def test_eta_after_a_step_limit_approval_counts_the_new_window():
    agent_map = build("delegate_researcher", step_count=12, max_steps=12)
    assert agent_map.eta.remaining_calls == mindmap.TYPICAL_LLM_CALLS - 1


def test_eta_counts_the_live_calls_when_step_count_lags():
    # The runner writes runs.step_count only when the run pauses or finishes, so it reads 0 while the run works.
    agent_map = build("delegate_operator", step_count=0, max_steps=3)  # 4 calls made: 1 step left in the window
    assert agent_map.eta.remaining_calls == 2


def test_eta_basis_after_more_calls_than_the_typical_run():
    events = [*SCENARIO[:2], *(llm(2 + 2 * i, "supervisor") for i in range(9))]
    eta = mindmap.build_map(detail(events, "running", max_steps=20), T0 + timedelta(seconds=20)).eta
    assert eta.remaining_calls == 1
    assert eta.basis.startswith("9 LLM calls done, ")
    assert "of about" not in eta.basis


def test_eta_is_paused_while_waiting_for_review():
    agent_map = build("approval_requested", "awaiting_approval")
    assert (agent_map.eta.label, agent_map.eta.seconds_left, agent_map.eta.finish_at) == ("Paused for review", None,
                                                                                         None)
    assert "after approval" in agent_map.eta.basis


def test_eta_reports_the_total_duration_once_finished():
    agent_map = build("completed", "completed")
    assert agent_map.eta.label == "Finished in 2 min 25 s"
    assert agent_map.eta.seconds_left is None


def test_eta_shows_minutes_for_long_estimates():
    events = SCENARIO[:3]  # the first call took 60 s: 60 s per call, 6 calls left
    slow = [*events[:2], {**events[2], "ts": (T0 + timedelta(seconds=61)).isoformat()}]
    agent_map = mindmap.build_map(detail(slow, "running"), T0 + timedelta(seconds=61))
    assert agent_map.eta.label == "About 6 min left"


@pytest.mark.parametrize(("tz", "expected"), [("UTC", "12:00"), ("Asia/Kolkata", "17:30"), ("Not/AZone", "12:00")])
def test_eta_text_adds_the_finish_clock_time(tz, expected):
    eta = mindmap.Eta(40, T0 + timedelta(seconds=20), "About 40 s left")
    assert mindmap.eta_text(eta, tz) == f"About 40 s left · done around {expected}"
    assert mindmap.eta_text(mindmap.Eta(None, None, "Paused for review"), tz) == "Paused for review"


# SVG ---------------------------------------------------------------------------------------------------
HOSTILE_TASK = "<script>alert(1)</script> & everything"
HOSTILE_INSTRUCTIONS = '"><img src=x onerror=1>'


def hostile_svg() -> str:
    events = [*SCENARIO[:2], llm(3, "supervisor", ("delegate", {"agent": "researcher",
                                                                "instructions": HOSTILE_INSTRUCTIONS}))]
    return mindmap.render_svg(mindmap.build_map(detail(events, "running", task=HOSTILE_TASK), T0 + timedelta(seconds=4)))


def test_render_svg_escapes_hostile_text():
    svg = hostile_svg()
    assert "<script" not in svg
    assert "<img" not in svg
    assert "&lt;script&gt;" in svg
    assert "&quot;&gt;&lt;img" in svg


def test_render_svg_uses_only_static_svg_elements():
    svg = hostile_svg()
    for banned in ("<script", "<foreignObject", "<animate", "onerror=1>", "<image", "href="):
        assert banned not in svg
    assert svg.startswith("<svg") and svg.endswith("</svg>")
    assert 'role="img"' in svg and "<title>" in svg and 'width="100%"' in svg and "viewBox=" in svg
    # Shown as an image, so the SVG carries its own styles, including the glow animation.
    assert f"<style>{mindmap.STYLESHEET}</style>" in svg and "@keyframes mm-pulse" in svg


def test_render_svg_follows_the_theme():
    agent_map = build("started")
    assert 'class="mm-map mm-light"' in mindmap.render_svg(agent_map)
    assert 'class="mm-map mm-light"' in mindmap.render_svg(agent_map, None)
    assert 'class="mm-map mm-dark"' in mindmap.render_svg(agent_map, "dark")


def test_eta_reads_well_for_sub_second_calls():
    events = [*SCENARIO[:2], {**llm(1, "supervisor"), "ts": (T0 + timedelta(seconds=1.3)).isoformat()}]
    eta = mindmap.build_map(detail(events, "running"), T0 + timedelta(seconds=1.3)).eta
    assert "under 1 s per call" in eta.basis
    assert eta.label == "About 2 s left"  # 6 calls x 0.3 s


def test_render_svg_marks_exactly_one_active_node_while_working():
    svg = mindmap.render_svg(build("research_calls"))
    assert svg.count('class="mm-node mm-active') == 1
    assert svg.count("mm-edge mm-edge-active") == 1
    for label in ("Supervisor", "Researcher", "Operator", "Tools", "Human review", "Finalize"):
        assert f">{label}</text>" in svg


def test_render_svg_while_paused_and_finished():
    paused = mindmap.render_svg(build("approval_requested", "awaiting_approval"))
    assert "mm-node mm-active" not in paused
    assert paused.count('class="mm-node mm-waiting') == 1
    assert paused.count("mm-edge mm-edge-active mm-edge-waiting") == 1
    finished = mindmap.render_svg(build("completed", "completed"))
    assert "mm-node mm-active" not in finished and "mm-edge mm-edge-active" not in finished
    assert finished.count("mm-node mm-done") == 6


def test_long_task_text_is_cut_to_two_lines():
    agent_map = mindmap.build_map(detail(SCENARIO[:2], "running", task="word " * 200), T0 + timedelta(seconds=2))
    svg = mindmap.render_svg(agent_map)
    root = svg.split('data-node="task"')[1].split("</g>")[0]
    assert root.count("<tspan") == 2
    assert "…" in root
