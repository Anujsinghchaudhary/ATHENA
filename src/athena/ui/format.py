"""Labels, icons, colors and time formatting for the console. Pure functions, no Streamlit."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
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


def last_report(events: list[dict[str, Any]]) -> str | None:
    """The last plain reply (no tool call) from a specialist in a turn: its report to the supervisor."""
    for event in reversed(events):
        data = event.get("data") or {}
        if event.get("event") == "llm_call" and not data.get("tool_calls") and data.get("text"):
            return data["text"]
    return None

# Code blocks in model output ----------------------------------------------------------------------------

@dataclass(frozen=True)
class Segment:
    """A piece of model text: prose (``kind`` "text") or a fenced code block (``kind`` "code")."""

    kind: str
    content: str
    language: str = ""
    # False for a code block whose closing fence has not arrived (the reply was cut off or is still being written).
    closed: bool = field(default=True, compare=False)


# An opening fence: 3+ backticks or tildes, then an optional info string (CommonMark). Any indent is accepted so
# fences nested in list items are recognized; the fence's indent is removed from its body lines.
_FENCE_OPEN = re.compile(r"^(?P<indent>[ \t]*)(?P<fence>`{3,}|~{3,})[ \t]*(?P<info>.*)$")
_FENCE_CLOSE = re.compile(r"^[ \t]*(?P<fence>`{3,}|~{3,})[ \t]*$")
_BLANK_EDGES = re.compile(r"^(?:[ \t]*\n)+|(?:\n[ \t]*)+$")
_LINE_BREAK = re.compile(r"\r\n?")


def _closes(line: str, fence: str) -> bool:
    """A closing fence uses the opening fence's character, at least as many times, and nothing else."""
    closing = _FENCE_CLOSE.match(line)
    return bool(closing) and closing["fence"][0] == fence[0] and len(closing["fence"]) >= len(fence)


def _dedent(line: str, indent: int) -> str:
    """``line`` without up to ``indent`` leading spaces or tabs (the opening fence's indent)."""
    return line[:indent].lstrip(" \t") + line[indent:]


def split_code_blocks(text: str) -> list[Segment]:
    """Split ``` / ~~~ fenced code blocks out of model text. Prose loses only its blank edge lines; code keeps its
    content exactly (without the newline before the closing fence and the fence's own indent). An unclosed fence
    runs to the end. CRLF and CR line endings are treated as LF."""
    if not (text or "").strip():
        return []
    lines = _LINE_BREAK.sub("\n", text).split("\n")
    if not any(_FENCE_OPEN.match(line) for line in lines):
        return [Segment("text", text)]
    segments: list[Segment] = []
    prose: list[str] = []

    def flush_prose() -> None:
        chunk = _BLANK_EDGES.sub("", "\n".join(prose))
        if chunk.strip():
            segments.append(Segment("text", chunk))
        prose.clear()

    index = 0
    while index < len(lines):
        opening = _FENCE_OPEN.match(lines[index])
        if not opening or (opening["fence"][0] == "`" and "`" in opening["info"]):
            prose.append(lines[index])
            index += 1
            continue
        flush_prose()
        fence, info, indent = opening["fence"], opening["info"].strip(), len(opening["indent"])
        body: list[str] = []
        index += 1
        while index < len(lines) and not _closes(lines[index], fence):
            body.append(_dedent(lines[index], indent))
            index += 1
        closed = index < len(lines)
        index += 1  # the closing fence (or the end of the text)
        code = "\n".join(body)
        if code.strip():
            segments.append(Segment("code", code, info.split()[0] if info else "", closed=closed))
    flush_prose()
    return segments


# tag -> (badge, label, st.code language). Badges and labels are fixed strings, never model input.
_JS = ("JS", "JavaScript", "javascript")
_TS = ("TS", "TypeScript", "typescript")
_PY = ("PY", "Python", "python")
_SHELL = ("SH", "Shell", "bash")
_PS = ("PS", "PowerShell", "powershell")
_YAML = ("YML", "YAML", "yaml")
_PLAIN = ("", "Plain text", None)
CODE_LANGUAGES: dict[str, tuple[str, str, str | None]] = {
    "js": _JS, "javascript": _JS, "mjs": _JS, "cjs": _JS, "node": _JS,
    "jsx": ("JSX", "JSX", "jsx"),
    "ts": _TS, "typescript": _TS,
    "tsx": ("TSX", "TSX", "tsx"),
    "py": _PY, "python": _PY, "python3": _PY,
    "json": ("JSON", "JSON", "json"),
    "bash": ("SH", "Bash", "bash"), "sh": _SHELL, "shell": _SHELL, "zsh": _SHELL, "console": _SHELL,
    "powershell": _PS, "ps1": _PS, "pwsh": _PS,
    "sql": ("SQL", "SQL", "sql"),
    "yaml": _YAML, "yml": _YAML,
    "toml": ("TOML", "TOML", "toml"),
    "html": ("HTML", "HTML", "html"),
    "xml": ("XML", "XML", "xml"),
    "css": ("CSS", "CSS", "css"),
    "go": ("GO", "Go", "go"), "golang": ("GO", "Go", "go"),
    "rust": ("RS", "Rust", "rust"), "rs": ("RS", "Rust", "rust"),
    "java": ("JAVA", "Java", "java"),
    "c": ("C", "C", "c"),
    "cpp": ("C++", "C++", "cpp"), "c++": ("C++", "C++", "cpp"),
    "cs": ("C#", "C#", "csharp"), "csharp": ("C#", "C#", "csharp"), "c#": ("C#", "C#", "csharp"),
    "diff": ("DIFF", "Diff", "diff"),
    "dockerfile": ("DOCKER", "Dockerfile", "docker"),
    "md": ("MD", "Markdown", "markdown"), "markdown": ("MD", "Markdown", "markdown"),
    "text": _PLAIN, "txt": _PLAIN, "plaintext": _PLAIN, "plain": _PLAIN,
    "": ("", "Code", None),
}
_LANGUAGE_TAG = re.compile(r"[A-Za-z0-9+#._-]{1,20}")


def code_language(tag: str) -> tuple[str, str, str | None]:
    """(badge, label, st.code language) for a fence's language tag. An unknown tag is shown as-is only when it is
    a short run of plain characters; anything else is plain text."""
    known = CODE_LANGUAGES.get((tag or "").lower())
    if known:
        return known
    if not _LANGUAGE_TAG.fullmatch(tag):
        return _PLAIN
    return ("", tag, tag.lower())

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


def _safe_model_id(option: dict[str, Any]) -> str:
    # ':' starts Streamlit icon/color directives in labels; ids were already limited to safe characters.
    return str(option.get("model", "")).replace(":", "∶")


def model_option_key(option_or_ref: dict[str, Any] | str) -> str:
    """Widget key for a picker row: ``model-opt-<tier>-<company>-<hash>``. Streamlit turns it into the CSS class
    ``st-key-...`` that the logo stylesheet (athena.ui.logos) matches, so only known words reach it."""
    from athena.providers.capabilities import COMPANIES

    option = {"ref": option_or_ref} if isinstance(option_or_ref, str) else option_or_ref
    ref = str(option.get("ref", ""))
    if ref == "auto":
        return "model-opt-auto"
    tier = option.get("tier") if option.get("tier") in ("free", "paid") else "paid"
    company = option.get("company") if option.get("company") in COMPANIES else "generic"
    return f"model-opt-{tier}-{company}-{hashlib.sha1(ref.encode()).hexdigest()[:10]}"


def model_row_label(option: dict[str, Any]) -> str:
    """'llama-4 · Groq' for a picker row: the model first, then where it runs."""
    source = safe_label(str(option.get("provider_label", "")), 30)
    suffix = " (default)" if option.get("default") else ""
    if option.get("source") == "connection" and option.get("shared"):
        suffix += " (shared)"
    return f"{_safe_model_id(option)} · {source}{suffix}"


def filter_models(models: list[dict[str, Any]], query: str, *, limit: int) -> tuple[list[dict[str, Any]], int]:
    """(rows to show, matches): models whose id or provider holds the query, at most ``limit`` rows, since a
    connection may list hundreds of models and each row is a widget."""
    needle = query.strip().lower()
    matches = [m for m in models
               if not needle or needle in f"{m.get('model', '')} {m.get('provider_label', '')}".lower()]
    return matches[:limit], len(matches)


def tier_badge(option: dict[str, Any]) -> tuple[str, str]:
    """(text, color): free models are green, paid (your own API key) blue."""
    return ("Free", "green") if option.get("tier") == "free" else ("Paid", "blue")


EFFORT_LABELS = {"none": "None", "minimal": "Minimal", "low": "Low", "medium": "Medium", "high": "High",
                 "xhigh": "Extra high", "max": "Max"}


def effort_label(effort: str) -> str:
    return EFFORT_LABELS.get(effort, str(effort).capitalize())


def picker_order(models: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Free models first, then paid, each in catalog order."""
    return sorted(models, key=lambda m: m.get("tier") != "free")


def effort_choice(option: dict[str, Any] | None, current: str | None) -> str | None:
    """The effort to show for a model: the current one if the model offers it, else its default. None when the
    model has no reasoning effort setting."""
    efforts = list((option or {}).get("reasoning_efforts") or [])
    if not efforts:
        return None
    if current in efforts:
        return current
    default = (option or {}).get("default_effort")
    return default if default in efforts else efforts[len(efforts) // 2]


def status_dot(status: str) -> tuple[str, str, str]:
    """(label, icon, color) for a connection status."""
    if status == "connected":
        return "Connected", ":material/check_circle:", "green"
    if status == "failed":
        return "Not connected", ":material/error:", "red"
    return "Not verified", ":material/radio_button_unchecked:", "gray"


# Skills and custom agents ------------------------------------------------------------------------------
DEFAULT_AGENT = "ATHENA"
_KEY_UNSAFE = re.compile(r"[^A-Za-z0-9-]")
_SKILL_LINK_PREFIXES = ("https://github.com/", "https://raw.githubusercontent.com/")


def agent_picker_label(agent: dict[str, Any] | None, skill_count: int) -> str:
    """The composer's Agent dropdown: 'ATHENA' or the agent's cleaned name, then ' · N skills' when there are any."""
    name = safe_label(str(agent.get("name", "")), 24) if agent else DEFAULT_AGENT
    if skill_count <= 0:
        return name
    return f"{name} · {skill_count} skill{'s' if skill_count != 1 else ''}"


def agent_option_key(agent_id: str | None) -> str:
    """Widget key for an agent row in the composer's Agent dropdown (and its CSS class)."""
    return f"composer-agent-{_KEY_UNSAFE.sub('', agent_id)}" if agent_id else "composer-agent-default"


def skill_option_key(skill_id: str) -> str:
    """Widget key for a skill checkbox in the composer's Agent dropdown."""
    return f"composer-skill-{_KEY_UNSAFE.sub('', skill_id)}"


def skill_source_badge(skill: dict[str, Any]) -> tuple[str, str, str]:
    """(text, color, icon) for where a skill came from."""
    if skill.get("source") == "github":
        return "GitHub", "blue", ":material/code:"
    return "Uploaded", "gray", ":material/upload_file:"


def skill_source_link(skill: dict[str, Any]) -> str | None:
    """The GitHub address a skill was installed from, only when it is an https GitHub URL (safe for a link)."""
    url = skill.get("source_url")
    if skill.get("source") != "github" or not isinstance(url, str):
        return None
    return url if url.startswith(_SKILL_LINK_PREFIXES) else None


def skill_saved_message(skill: dict[str, Any], verb: str) -> str:
    """The flash after an install or upload. Skills are keyed by name, so a same-name skill is replaced: say so."""
    name = safe_label(str(skill.get("name", "")), 64)
    if skill.get("created", True):
        return f"{verb} {name}."
    return f"Updated {name}: it replaced your skill with the same name."


def run_skill_ids(agent: dict[str, Any] | None, chosen: list[str]) -> list[str]:
    """The extra skills to send with a run: the chosen ones the agent does not already include, order kept."""
    own = set((agent or {}).get("skill_ids") or [])
    extra: list[str] = []
    for skill_id in chosen:
        if skill_id not in own and skill_id not in extra:
            extra.append(skill_id)
    return extra
