"""Console helpers: time formatting, filters, labels, Markdown escaping and the preferences schema."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from athena.preferences import UserPreferences
from athena.ui import format as fmt

NOW = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("delta", "expected"),
    [
        (timedelta(seconds=3), "just now"),
        (timedelta(seconds=42), "42 s ago"),
        (timedelta(minutes=5, seconds=10), "5 min ago"),
        (timedelta(hours=3, minutes=59), "3 h ago"),
        (timedelta(days=1, hours=2), "yesterday"),
        (timedelta(days=4), "4 d ago"),
        (timedelta(days=30), "Nov 23"),
        (timedelta(seconds=-30), "just now"),  # clock skew never shows the future
    ],
)
def test_relative_times(delta, expected):
    assert fmt.relative(NOW - delta, NOW) == expected


def test_absolute_times_use_the_browser_time_zone():
    moment = datetime(2026, 12, 23, 9, 5, tzinfo=UTC)
    assert fmt.absolute(moment, "Asia/Kolkata", NOW) == "Dec 23, 14:35"
    assert fmt.absolute(moment, None, NOW) == "Dec 23, 09:05"
    assert fmt.absolute(moment, "Not/AZone", NOW) == "Dec 23, 09:05"
    assert fmt.absolute(moment - timedelta(days=400), "UTC", NOW) == "Nov 18 2025, 09:05"
    assert fmt.absolute(datetime(2026, 12, 3, 7, 0, tzinfo=UTC), "UTC", NOW) == "Dec 3, 07:00"


def test_when_handles_iso_strings_and_missing_values():
    assert fmt.when("2026-12-23T11:55:00+00:00", "relative", None, NOW) == "5 min ago"
    assert fmt.when(None, "relative", None, NOW) == "—"
    assert fmt.when("not a time", "absolute", None, NOW) == "—"
    assert fmt.age("2026-12-23T10:30:00+00:00", NOW) == "1 h"


def test_counts_and_filters():
    runs = [
        {"id": "a1", "status": "awaiting_approval", "task": "Checkout timeouts in EU"},
        {"id": "b2", "status": "running", "task": "Search index lag"},
        {"id": "c3", "status": "queued", "task": "Login errors"},
        {"id": "d4", "status": "completed", "task": "Checkout retry storm"},
        {"id": "e5", "status": "rejected", "task": "Refund everyone"},
        {"id": "f6", "status": "failed", "task": "Payments outage"},
    ]
    assert fmt.counts(runs) == {"review": 1, "active": 2, "completed": 1, "stopped": 2}
    assert [r["id"] for r in fmt.filter_runs(runs, "active", "")] == ["b2", "c3"]
    assert [r["id"] for r in fmt.filter_runs(runs, "all", "checkout")] == ["a1", "d4"]
    assert [r["id"] for r in fmt.filter_runs(runs, "stopped", "")] == ["e5", "f6"]
    assert [r["id"] for r in fmt.filter_runs(runs, "all", "c3")] == ["c3"]  # run id prefix
    assert fmt.filter_runs(runs, "unknown-view", "") == runs


def test_one_line_and_short_id():
    assert fmt.one_line("  two\n\nlines  ", 50) == "two lines"
    assert fmt.one_line("abcdefghij", 5) == "abcd…"
    assert fmt.short_id("180c1e05-2408-4076-acbe-69d28d8b6867") == "180c1e05"


def test_untrusted_names_never_reach_markdown_labels():
    assert fmt.field_label("ticket_title") == "Ticket title"
    for hostile in ("![x](http://evil/p.png)", ":red[alert]", "**bold**", "Title", "a b"):
        assert fmt.field_label(hostile) is None  # rendered with st.text instead
    assert fmt.tool_meta("![x](http://evil)").label == "Unknown tool"
    assert fmt.tool_meta("create_ticket").label == "Create ticket"


def test_event_labels_never_echo_unknown_tool_names():
    event = {"event": "llm_call", "actor": "llm:openai",
             "data": {"agent": "operator", "tool_calls": [{"name": "![x](http://evil)"}, {"name": "create_ticket"}]}}
    label = fmt.describe_event(event).label
    assert label == "Operator chose to unknown tool, create ticket"
    replay = {"event": "tool_result", "actor": "tool:create_ticket", "data": {"ok": True, "replayed": True}}
    assert fmt.describe_event(replay).label == "Create ticket done (result reused after restart)"
    decided = {"event": "approval_decided", "actor": "reviewer:mallory **bold**", "data": {"decision": "reject"}}
    assert fmt.describe_event(decided).label == "Rejected by a reviewer"


def test_every_status_has_a_label_icon_and_color():
    for status in ("queued", "running", "awaiting_approval", "completed", "rejected", "failed"):
        meta = fmt.status_meta(status)
        assert meta.label and meta.icon.startswith(":material/") and meta.color != ""


def test_active_run_marker_does_not_reuse_an_llm_mode_label():
    assert fmt.ACTIVE_MARKER == "Working"
    assert fmt.ACTIVE_MARKER not in {mode.label for mode in fmt.LLM_MODES.values()}


def test_preferences_defaults_and_validation():
    assert UserPreferences().model_dump() == {
        "refresh_seconds": 15, "default_view": "all", "page_size": 20, "time_format": "relative",
        "confirm_decisions": True, "default_provider": "server",
    }
    assert UserPreferences.model_validate({"page_size": 50}).page_size == 50
    for bad in ({"refresh_seconds": 7}, {"default_provider": "gemini"}, {"unknown": 1}):
        with pytest.raises(ValidationError):
            UserPreferences.model_validate(bad)

def test_safe_label_removes_markdown_from_sidebar_titles():
    hostile = "![x](http://evil/p.png) [click](http://evil) :red[alert] :material/key: **b** _i_ `c` $x$ <b>"
    label = fmt.safe_label(hostile, 200)
    for char in "![]():*_`$<>":
        assert char not in label
    assert fmt.safe_label("Checkout is failing for EU customers", 20) == "Checkout is failing…"
    assert fmt.safe_label("   ", 20) == "Untitled run"
    assert fmt.safe_label("# heading\n- item", 40) == "heading - item"


def test_history_label_colors_the_status_icon_and_keeps_the_task_safe():
    assert fmt.history_label("Checkout is failing", "completed", 40) == (
        ":green[:material/check_circle:] Checkout is failing")
    assert fmt.history_label("x", "awaiting_approval", 40).startswith(":orange[:material/pending_actions:] ")
    assert fmt.history_label("x", "mystery", 40) == ":gray[:material/help:] x"
    hostile = fmt.history_label(":red[boom] ![x](http://evil)", "failed", 80)
    prefix = ":red[:material/error:] "
    assert hostile.startswith(prefix)
    for char in "![]():":
        assert char not in hostile.removeprefix(prefix)


def test_history_groups_by_day_in_the_viewer_time_zone():
    assert fmt.history_group("2026-12-23T09:00:00+00:00", "UTC", NOW) == "Today"
    assert fmt.history_group("2026-12-22T09:00:00+00:00", "UTC", NOW) == "Yesterday"
    assert fmt.history_group("2026-12-18T09:00:00+00:00", "UTC", NOW) == "Previous 7 days"
    assert fmt.history_group("2026-12-01T09:00:00+00:00", "UTC", NOW) == "Previous 30 days"
    assert fmt.history_group("2026-10-01T09:00:00+00:00", "UTC", NOW) == "Older"
    # 23:30 UTC on the 22nd is already the 23rd in Kolkata
    assert fmt.history_group("2026-12-22T23:30:00+00:00", "Asia/Kolkata", NOW) == "Today"


def test_conversation_splits_turns_at_reviews_and_decisions():
    events = [{"event": e, "actor": a, "data": d} for e, a, d in [
        ("run_created", "user:maya", {}),
        ("run_started", "system:worker", {}),
        ("llm_call", "llm:openai", {"agent": "supervisor", "tool_calls": [{"name": "delegate"}]}),
        ("approval_requested", "system:worker", {"id": "esc_1", "reason": "approve?"}),
        ("approval_decided", "reviewer:maya", {"decision": "approve", "comment": "ok"}),
        ("decision_applied", "system:worker", {}),
        ("llm_call", "llm:openai", {"agent": "supervisor", "tool_calls": [{"name": "finish"}]}),
        ("run_completed", "system:worker", {}),
    ]]
    turns = fmt.conversation(events)
    assert [t["role"] for t in turns] == ["assistant", "user", "assistant"]
    assert turns[0]["escalation"]["id"] == "esc_1" and len(turns[0]["events"]) == 2
    assert turns[1]["data"]["decision"] == "approve"
    assert len(turns[2]["events"]) == 3
    assert fmt.steps_label(turns[2]["events"], working=False) == "Worked through 1 step"
    assert fmt.conversation([]) == [{"role": "assistant", "events": [], "escalation": None}]


def test_model_label_marks_shared_connections_only():
    own = {"provider_label": "Groq", "model": "llama-4", "source": "connection", "shared": False}
    shared = {**own, "shared": True}
    server = {"provider_label": "OpenAI", "model": "gpt", "source": "server", "shared": True, "default": True}
    assert fmt.model_label(own) == "Groq · llama-4"
    assert fmt.model_label(shared) == "Groq · llama-4 (shared)"
    assert fmt.model_label(server) == "OpenAI · gpt (default)"


def test_conversation_keeps_answers_and_replies_in_order():
    events = [{"event": e, "actor": a, "data": d} for e, a, d in [
        ("run_started", "system:worker", {}),
        ("llm_call", "llm:openai", {"agent": "supervisor", "tool_calls": [{"name": "finish"}]}),
        ("run_completed", "system:worker", {"final_answer": "Hi! What should I look into?"}),
        ("run_completed", "system:worker", {"final_answer": "Hi! What should I look into?"}),  # a re-sync
        ("follow_up_added", "user:guest:abc", {"reply_id": 7, "message": "EU checkout timeouts"}),
        ("follow_up_started", "system:worker", {"reply_id": 7}),
        ("llm_call", "llm:openai", {"agent": "supervisor", "tool_calls": [{"name": "finish"}]}),
        ("run_completed", "system:worker", {"final_answer": "RB-PAY-007 covers it."}),
    ]]
    turns = fmt.conversation(events)
    assert [(t["role"], t.get("kind")) for t in turns] == [("assistant", None), ("user", "reply"), ("assistant", None)]
    assert turns[0]["answer"] == "Hi! What should I look into?"
    assert turns[1]["data"]["message"] == "EU checkout timeouts" and turns[1]["actor"] == "user:guest:abc"
    assert turns[2]["answer"] == "RB-PAY-007 covers it."
    assert fmt.steps_label(turns[2]["events"], working=False) == "Worked through 1 step"
