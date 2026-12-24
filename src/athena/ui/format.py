"""Labels, icons, colors and time formatting for the console. Pure functions, no Streamlit."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


@dataclass(frozen=True)
class Meta:
    label: str
    icon: str
    color: str = "gray"


STATUS: dict[str, Meta] = {
    "queued": Meta("Queued", ":material/schedule:", "gray"),
    "running": Meta("Running", ":material/autorenew:", "blue"),
    "awaiting_approval": Meta("Needs review", ":material/pending_actions:", "orange"),
    "completed": Meta("Completed", ":material/check_circle:", "green"),
    "rejected": Meta("Rejected", ":material/block:", "violet"),
    "failed": Meta("Failed", ":material/error:", "red"),
}
ACTIVE = frozenset({"queued", "running"})
# The word beside the pulse dot in an active run's header. Not "Live", which names an LLM mode (LLM_MODES).
ACTIVE_MARKER = "Working"
STOPPED = frozenset({"rejected", "failed"})

# Filters on the Runs page: key -> (label, statuses or None for all)
VIEWS: dict[str, tuple[str, frozenset[str] | None]] = {
    "all": ("All", None),
    "review": ("Needs review", frozenset({"awaiting_approval"})),
    "active": ("Active", ACTIVE),
    "completed": ("Completed", frozenset({"completed"})),
    "stopped": ("Stopped", STOPPED),
}

TOOLS: dict[str, Meta] = {
    "create_ticket": Meta("Create ticket", ":material/confirmation_number:"),
    "send_notification": Meta("Send notification", ":material/campaign:"),
    "search_knowledge_base": Meta("Search knowledge base", ":material/menu_book:"),
    "search_memory": Meta("Search memory", ":material/history:"),
    "delegate": Meta("Delegate", ":material/forward_to_inbox:"),
    "finish": Meta("Finish", ":material/flag:"),
}

AGENTS = {"supervisor": "Supervisor", "researcher": "Researcher", "operator": "Operator"}
PROVIDERS = {"openai": "OpenAI", "anthropic": "Anthropic"}
ESCALATIONS = {
    "tool_approval": "Actions need approval",
    "step_limit": "Step budget used up",
    "invalid_tool_calls": "Repeated invalid tool calls",
}
LLM_MODES = {
    "replay": Meta("Replay", ":material/replay:", "violet"),
    "live": Meta("Live", ":material/bolt:", "green"),
    "record": Meta("Record", ":material/radio_button_checked:", "red"),
}


def status_meta(status: str) -> Meta:
    return STATUS.get(status, Meta(status.replace("_", " ").capitalize(), ":material/help:"))


def tool_meta(name: str) -> Meta:
    """Never echoes an unknown name: tool names can come from model output."""
    return TOOLS.get(name, Meta("Unknown tool", ":material/build:"))


_IDENTIFIER = re.compile(r"[a-z][a-z0-9_]{0,40}")


def field_label(name: str) -> str | None:
    """Label for a schema field name, or None when the name is not a plain identifier (render it as text)."""
    return name.replace("_", " ").capitalize() if _IDENTIFIER.fullmatch(name) else None


def short_id(run_id: str) -> str:
    return run_id.split("-")[0] if "-" in run_id else run_id[:8]


def one_line(text: str, limit: int) -> str:
    """Collapse whitespace and cut to ``limit`` characters with an ellipsis."""
    flat = re.sub(r"\s+", " ", text or "").strip()
    return flat if len(flat) <= limit else flat[: max(limit - 1, 1)].rstrip() + "…"


def parse_ts(value: str | datetime | None) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def relative(moment: datetime, now: datetime) -> str:
    seconds = int((now - moment).total_seconds())
    if seconds < 0:
        seconds = 0
    if seconds < 10:
        return "just now"
    if seconds < 60:
        return f"{seconds} s ago"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes} min ago"
    hours = minutes // 60
    if hours < 24:
        return f"{hours} h ago"
    days = hours // 24
    if days == 1:
        return "yesterday"
    if days < 7:
        return f"{days} d ago"
    return f"{moment:%b} {moment.day}"


def age(value: str | datetime | None, now: datetime | None = None) -> str:
    """How long something has been waiting: "40 s", "5 min", "3 h", "2 d"."""
    moment = parse_ts(value)
    if moment is None:
        return "—"
    seconds = max(int(((now or datetime.now(UTC)) - moment).total_seconds()), 0)
    if seconds < 60:
        return f"{seconds} s"
    if seconds < 3600:
        return f"{seconds // 60} min"
    if seconds < 86400:
        return f"{seconds // 3600} h"
    return f"{seconds // 86400} d"


def absolute(moment: datetime, tz_name: str | None, now: datetime | None = None) -> str:
    try:
        tz = ZoneInfo(tz_name) if tz_name else UTC
    except (ZoneInfoNotFoundError, ValueError):
        tz = UTC
    local = moment.astimezone(tz)
    current = (now or datetime.now(UTC)).astimezone(tz)
    year = "" if local.year == current.year else f" {local.year}"
    return f"{local:%b} {local.day}{year}, {local:%H:%M}"


def when(value: str | datetime | None, time_format: str, tz_name: str | None, now: datetime | None = None) -> str:
    moment = parse_ts(value)
    if moment is None:
        return "—"
    now = now or datetime.now(UTC)
    return relative(moment, now) if time_format == "relative" else absolute(moment, tz_name, now)


def duration(start: str | datetime | None, end: str | datetime | None) -> str:
    a, b = parse_ts(start), parse_ts(end)
    if a is None or b is None:
        return "—"
    seconds = max(int((b - a).total_seconds()), 0)
    if seconds < 60:
        return f"{seconds} s"
    if seconds < 3600:
        return f"{seconds // 60} min {seconds % 60} s"
    return f"{seconds // 3600} h {seconds % 3600 // 60} min"


def describe_event(event: dict[str, Any]) -> Meta:
    """Timeline label for an audit event. Only names written by ATHENA's own code reach the label."""
    name = event.get("event", "")
    data = event.get("data") or {}
    actor = event.get("actor", "")
    if name == "llm_call":
        agent = AGENTS.get(data.get("agent", ""), "Agent")
        calls = [tool_meta(c.get("name", "")).label.lower() for c in data.get("tool_calls", [])]
        what = f"chose to {', '.join(calls)}" if calls else "replied"
        return Meta(f"{agent} {what}", ":material/psychology:", "blue")
    if name == "tool_result":
        meta = tool_meta(actor.removeprefix("tool:"))
        if not data.get("ok"):
            return Meta(f"{meta.label} failed", ":material/error:", "red")
        suffix = " (result reused after restart)" if data.get("replayed") else ""
        return Meta(f"{meta.label} done{suffix}", meta.icon, "green")
    if name == "approval_decided":
        verb = "Approved" if data.get("decision") == "approve" else "Rejected"
        return Meta(f"{verb} by a reviewer", ":material/gavel:", "green" if verb == "Approved" else "violet")
    fixed = {
        "run_created": Meta("Run created", ":material/add_circle:"),
        "run_started": Meta("Run started", ":material/play_circle:", "blue"),
        "approval_requested": Meta("Waiting for review", ":material/pending_actions:", "orange"),
        "decision_applied": Meta("Decision applied", ":material/task_alt:", "blue"),
        "run_recovery_enqueued": Meta("Recovery queued after a worker restart", ":material/restart_alt:", "orange"),
        "run_resumed": Meta("Resumed from the last checkpoint", ":material/history:", "orange"),
        "invalid_turn": Meta("Invalid tool call rejected", ":material/report:", "orange"),
        "transient_error": Meta("Temporary error, will retry", ":material/warning:", "orange"),
        "run_completed": Meta("Run completed", ":material/check_circle:", "green"),
        "run_rejected": Meta("Run stopped after rejection", ":material/block:", "violet"),
        "run_failed": Meta("Run failed", ":material/error:", "red"),
    }
    return fixed.get(name, Meta(name.replace("_", " ").capitalize(), ":material/circle:"))


def counts(runs: list[dict[str, Any]]) -> dict[str, int]:
    result = {"review": 0, "active": 0, "completed": 0, "stopped": 0}
    for run in runs:
        status = run.get("status")
        if status == "awaiting_approval":
            result["review"] += 1
        elif status in ACTIVE:
            result["active"] += 1
        elif status == "completed":
            result["completed"] += 1
        elif status in STOPPED:
            result["stopped"] += 1
    return result


def filter_runs(runs: list[dict[str, Any]], view: str, query: str) -> list[dict[str, Any]]:
    statuses = VIEWS.get(view, VIEWS["all"])[1]
    needle = query.strip().lower()
    return [
        run
        for run in runs
        if (statuses is None or run.get("status") in statuses)
        and (not needle or needle in run.get("task", "").lower() or run.get("id", "").startswith(needle))
    ]

# Chat layout ---------------------------------------------------------------------------------------------

_LABEL_ALLOWED = re.compile(r"[^\w .,;?'\"%&/@+=-]|_", re.UNICODE)


def safe_label(text: str, limit: int) -> str:
    """Untrusted text for widget labels (buttons, popovers), which render a Markdown subset.

    Keeps letters, digits and plain punctuation only, so no link, image, emphasis, code, LaTeX or Streamlit
    directive (``:red[...]``, ``:material/...:``) can form. Long text is cut with an ellipsis.
    """
    cleaned = re.sub(r"\s+", " ", _LABEL_ALLOWED.sub(" ", text or "")).strip().lstrip("-+=>!#. ")
    return one_line(cleaned, limit) or "Untitled run"


def history_label(task: str, status: str, limit: int) -> str:
    """Sidebar row label: the status icon in its semantic color, then the task cleaned by ``safe_label``."""
    meta = status_meta(status)
    return f":{meta.color}[{meta.icon}] {safe_label(task, limit)}"


def history_group(value: str | datetime | None, tz_name: str | None, now: datetime | None = None) -> str:
    """Sidebar section for a run, by its creation day in the viewer's time zone."""
    moment = parse_ts(value)
    if moment is None:
        return "Older"
    try:
        tz = ZoneInfo(tz_name) if tz_name else UTC
    except (ZoneInfoNotFoundError, ValueError):
        tz = UTC
    days = ((now or datetime.now(UTC)).astimezone(tz).date() - moment.astimezone(tz).date()).days
    if days <= 0:
        return "Today"
    if days == 1:
        return "Yesterday"
    if days < 7:
        return "Previous 7 days"
    if days < 30:
        return "Previous 30 days"
    return "Older"


HISTORY_GROUPS = ("Today", "Yesterday", "Previous 7 days", "Previous 30 days", "Older")


def conversation(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Split a run's audit events into chat turns.

    Assistant turns hold the agents' steps and end when the run asks for a review (``escalation``) or finishes
    (``answer``, the final answer of that part of the conversation). Each reviewer decision becomes a user turn
    (``kind`` "decision"), and so does each reply to a finished run (``kind`` "reply"). The task itself is the first
    user message and is not an event here.
    """
    turns: list[dict[str, Any]] = []
    current: dict[str, Any] = {"role": "assistant", "events": [], "escalation": None}
    for event in events:
        name = event.get("event")
        if name == "run_created":
            continue
        if name == "approval_requested":
            current["escalation"] = event.get("data") or {}
            turns.append(current)
            current = {"role": "assistant", "events": [], "escalation": None}
        elif name in ("approval_decided", "follow_up_added"):
            if current["events"]:
                turns.append(current)
                current = {"role": "assistant", "events": [], "escalation": None}
            turns.append({"role": "user", "kind": "decision" if name == "approval_decided" else "reply",
                          "actor": event.get("actor", ""), "ts": event.get("ts"), "data": event.get("data") or {}})
        else:
            if name in ("run_completed", "run_rejected") and (event.get("data") or {}).get("final_answer"):
                current["answer"] = event["data"]["final_answer"]  # a later re-sync repeats the same answer
            current["events"].append(event)
    if current["events"] or not turns:
        turns.append(current)
    return turns


def steps_label(events: list[dict[str, Any]], working: bool) -> str:
    thoughts = sum(1 for e in events if e.get("event") == "llm_call")
    tools = sum(1 for e in events if e.get("event") == "tool_result")
    parts = [f"{thoughts} step{'s' if thoughts != 1 else ''}"]
    if tools:
        parts.append(f"{tools} tool call{'s' if tools != 1 else ''}")
    return ("Working · " if working else "Worked through ") + " · ".join(parts)

# Providers and models ----------------------------------------------------------------------------------
def provider_label(key: str) -> str:
    from athena.connections.catalog import BY_KEY

    preset = BY_KEY.get(key)
    return preset.label if preset else PROVIDERS.get(key, key)


def model_label(option: dict[str, Any]) -> str:
    """'Groq · llama-4' for the model dropdown. Labels render a Markdown subset, so ':' (which starts Streamlit
    icon and color directives) is shown as the look-alike '∶'; ids were already limited to safe characters."""
    model = str(option.get("model", "")).replace(":", "∶")
    source = safe_label(str(option.get("provider_label", "")), 30)
    suffix = " (default)" if option.get("default") else ""
    if option.get("source") == "connection" and option.get("shared"):
        suffix += " (shared)"
    return f"{source} · {model}{suffix}"


def status_dot(status: str) -> tuple[str, str, str]:
    """(label, icon, color) for a connection status."""
    if status == "connected":
        return "Connected", ":material/check_circle:", "green"
    if status == "failed":
        return "Not connected", ":material/error:", "red"
    return "Not verified", ":material/radio_button_unchecked:", "gray"
