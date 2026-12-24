"""Live agent mind map for a run: who is working now, on what, and when the run should finish. Pure, no Streamlit.

Everything comes from GET /runs/{id} (status, events, pending_escalation, step_count, max_steps). Only names written by
ATHENA's own code reach labels; the task and the supervisor's delegate instructions are untrusted text and are
HTML-escaped in the SVG. The SVG holds no script, foreignObject or SMIL animation; the glow is CSS animation from
assets/mindmap.css, embedded in the SVG and keyed on the ``mm-*`` classes set here. (``st.html`` would strip an
inline SVG entirely, because Streamlit's DOMPurify setup allows the HTML profile only, so the console shows the
SVG with ``st.image``.)
"""

from __future__ import annotations

import html
import textwrap
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from functools import reduce
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from athena.ui import format as fmt

# ETA heuristics. The console has no model of provider latency, so the estimate is deliberately simple:
# remaining LLM calls x the run's own pace so far.
DEFAULT_SECONDS_PER_STEP = 8  # assumed seconds per LLM call until the run has made its first one
TYPICAL_LLM_CALLS = 7  # LLM calls in the recorded incident scenario (tests/support/scenario.py)

SPECIALISTS = ("researcher", "operator")
TASK_LIMIT = 300  # characters of task text kept per node before wrapping
FINALIZE_TASK = "Writing the final answer"
FINALIZED_TASK = "Wrote the final answer"

# key -> (label, Streamlit icon, what the node does; shown until it gets a task of its own)
NODES: dict[str, tuple[str, str, str]] = {
    "task": ("Task", ":material/assignment:", ""),
    "supervisor": (fmt.AGENTS["supervisor"], ":material/hub:", "Plans the work and delegates"),
    "researcher": (fmt.AGENTS["researcher"], ":material/travel_explore:", "Searches runbooks and past incidents"),
    "operator": (fmt.AGENTS["operator"], ":material/engineering:", "Opens tickets, sends notifications"),
    "tools": ("Tools", ":material/build:", "Runs the agents' tool calls"),
    "human_review": ("Human review", ":material/gavel:", "Approves actions that change systems"),
    "finalize": ("Finalize", ":material/flag:", "Writes the final answer"),
}


@dataclass(frozen=True)
class MapNode:
    key: str
    label: str
    icon: str
    state: str = "idle"  # idle | active | done | waiting | failed
    task: str = ""
    tag: str = ""  # overrides the state's word in the corner, e.g. "Proposed" for tool calls that have not run


@dataclass(frozen=True)
class Eta:
    seconds_left: int | None
    finish_at: datetime | None
    label: str
    basis: str = ""
    remaining_calls: int = 0


@dataclass(frozen=True)
class AgentMap:
    nodes: tuple[MapNode, ...]
    active_key: str | None
    headline: str
    eta: Eta
    via: str | None = None  # the specialist whose tool calls the Tools node runs

    def node(self, key: str) -> MapNode:
        return next(n for n in self.nodes if n.key == key)

    @property
    def active(self) -> MapNode | None:
        return self.node(self.active_key) if self.active_key else None


# Who is working now ------------------------------------------------------------------------------------
@dataclass(frozen=True)
class _Progress:
    active: str | None = None
    visited: tuple[str, ...] = ()
    tasks: dict[str, str] = field(default_factory=dict)
    via: str | None = None
    waiting: bool = False
    started: bool = False
    outcome: str | None = None  # completed | rejected | failed
    stopped_at: str | None = None
    review_kind: str | None = None
    review_agent: str | None = None
    proposed: bool = False  # the latest tool calls have no result yet (for example, waiting for approval)


def _activate(p: _Progress, key: str, task: str | None = None, via: str | None = None) -> _Progress:
    visited = p.visited if key in p.visited else (*p.visited, key)
    tasks = p.tasks if task is None else {**p.tasks, key: task}
    return replace(p, active=key, visited=visited, tasks=tasks, waiting=False, via=via or p.via)


def _arguments(call: dict[str, Any]) -> dict[str, Any]:
    args = call.get("arguments")
    return args if isinstance(args, dict) else {}


def _supervisor_turn(p: _Progress, calls: list[dict[str, Any]]) -> _Progress:
    for call in calls:
        args = _arguments(call)
        if call.get("name") == "delegate" and args.get("agent") in SPECIALISTS:
            instructions = fmt.one_line(str(args.get("instructions", "")), TASK_LIMIT)
            return _activate(p, args["agent"], instructions, via=args["agent"])
        if call.get("name") == "finish":
            return _activate(p, "finalize", FINALIZE_TASK)
    return _activate(p, "supervisor")


def _on_llm_call(p: _Progress, event: dict[str, Any]) -> _Progress:
    data = event.get("data") or {}
    agent = data.get("agent")
    calls = [c for c in data.get("tool_calls") or [] if isinstance(c, dict)]
    if agent == "supervisor":
        return _supervisor_turn(p, calls)
    if agent not in SPECIALISTS:
        return p  # never echo an agent name ATHENA did not write
    if calls:
        labels = ", ".join(dict.fromkeys(fmt.tool_meta(str(c.get("name", ""))).label for c in calls))
        return replace(_activate(p, "tools", labels, via=agent), proposed=True)
    return _activate(p, "supervisor")  # a report goes back to the supervisor


def _on_tool_result(p: _Progress, _event: dict[str, Any]) -> _Progress:
    return replace(_activate(p, p.via or "supervisor"), proposed=False)


def _on_approval_requested(p: _Progress, event: dict[str, Any]) -> _Progress:
    data = event.get("data") or {}
    kind = data.get("kind")
    agent = data.get("agent") if data.get("agent") in fmt.AGENTS else None
    reviewing = _activate(p, "human_review", fmt.ESCALATIONS.get(str(kind), "Review"))
    return replace(reviewing, waiting=True, review_kind=kind, review_agent=agent)


def _on_approval_decided(p: _Progress, event: dict[str, Any]) -> _Progress:
    data = event.get("data") or {}
    if data.get("decision") != "approve":
        return replace(p, waiting=False)
    kind = data.get("kind") or p.review_kind
    return _activate(p, "tools" if kind == "tool_approval" else p.review_agent or "supervisor")


def _on_invalid_turn(p: _Progress, event: dict[str, Any]) -> _Progress:
    agent = str(event.get("actor", "")).removeprefix("agent:")
    return _activate(p, agent) if agent in fmt.AGENTS else p


def _on_started(p: _Progress, _event: dict[str, Any]) -> _Progress:
    return replace(p if p.active else _activate(p, "supervisor"), started=True)


def _finished(outcome: str) -> Callable[[_Progress, dict[str, Any]], _Progress]:
    def handle(p: _Progress, _event: dict[str, Any]) -> _Progress:
        stopped_at = None if outcome == "completed" else p.active
        done = outcome == "completed" and "finalize" in p.visited
        tasks = {**p.tasks, "finalize": FINALIZED_TASK} if done else p.tasks
        return replace(p, outcome=outcome, stopped_at=stopped_at, active=None, waiting=False, tasks=tasks)
    return handle


_HANDLERS: dict[str, Callable[[_Progress, dict[str, Any]], _Progress]] = {
    "run_started": _on_started,
    "llm_call": _on_llm_call,
    "tool_result": _on_tool_result,
    "approval_requested": _on_approval_requested,
    "approval_decided": _on_approval_decided,
    "invalid_turn": _on_invalid_turn,
    "run_completed": _finished("completed"),
    "run_rejected": _finished("rejected"),
    "run_failed": _finished("failed"),
}


def _step(p: _Progress, event: dict[str, Any]) -> _Progress:
    if p.outcome:
        return p
    handler = _HANDLERS.get(str(event.get("event", "")))
    return handler(p, event) if handler else p


def _reconcile(p: _Progress, detail: dict[str, Any]) -> _Progress:
    """The run's status wins over a partial event list (the API returns at most 200 events)."""
    status = detail.get("status")
    if status in ("completed", "rejected", "failed") and not p.outcome:
        return _finished(str(status))(p, {})
    if status == "awaiting_approval" and not p.waiting:
        pending = detail.get("pending_escalation") or {}
        return _on_approval_requested(p, {"data": pending})
    if status in fmt.ACTIVE and p.active is None and not p.outcome:
        return _activate(p, "supervisor")
    return p


def _node(key: str, p: _Progress) -> MapNode:
    label, icon, hint = NODES[key]
    tag = ""
    if key == "task":
        state = "done" if p.outcome == "completed" else "idle"
    elif key == p.active:
        state = "waiting" if p.waiting else "active"
    elif key == p.stopped_at:
        state = "failed"
    elif key == "tools" and p.proposed:  # proposed calls that have not run: never shown as done
        state, tag = "idle", "Not run" if p.outcome else "Proposed"
    else:
        state = "done" if key in p.visited else "idle"
    return MapNode(key, label, icon, state, p.tasks.get(key) or hint, tag)


def _headline(p: _Progress, status: str, active: MapNode | None) -> str:
    if p.outcome == "completed":
        return "Completed: the final answer is ready"
    if p.outcome == "rejected":
        return "Stopped: a reviewer rejected the run"
    if p.outcome == "failed":
        return "Failed: the run stopped with an error"
    if active is None:
        return "Waiting"
    if status == "queued" and not p.started:
        return "Queued: the Supervisor starts next"
    if p.waiting:
        return f"Waiting for {active.label}: {active.task}"
    return f"{active.label} is working: {active.task}"


def build_map(detail: dict[str, Any], now: datetime) -> AgentMap:
    events = list(detail.get("events") or [])
    task = fmt.one_line(str(detail.get("task", "")), TASK_LIMIT)
    progress = _reconcile(reduce(_step, events, _Progress(tasks={"task": task, "supervisor": task})), detail)
    nodes = tuple(_node(key, progress) for key in NODES)
    active = next((n for n in nodes if n.key == progress.active), None)
    status = str(detail.get("status", ""))
    eta = estimate_eta(events, status, detail.get("step_count"), detail.get("max_steps"), now,
                       created_at=detail.get("created_at"))
    return AgentMap(nodes, progress.active, _headline(progress, status, active), eta, via=progress.via)


# Estimated time of completion --------------------------------------------------------------------------
def _timeline(events: list[dict[str, Any]]) -> list[tuple[datetime, str]]:
    stamped = ((fmt.parse_ts(e.get("ts")), str(e.get("event", ""))) for e in events)
    return [(ts, name) for ts, name in stamped if ts is not None]


def _working_seconds(timeline: list[tuple[datetime, str]], start: datetime, end: datetime) -> float:
    """Seconds between ``start`` and ``end``, minus the time spent waiting for a reviewer."""
    total, paused, previous = 0.0, False, None
    for ts, name in timeline:
        if ts < start or ts > end:
            continue
        if previous is not None and not paused:
            total += (ts - previous).total_seconds()
        paused = name == "approval_requested" or (paused and name != "approval_decided")
        previous = ts
    return total


def _pace(timeline: list[tuple[datetime, str]]) -> tuple[float, bool]:
    """(seconds per LLM call, measured) where measured is False when the default had to be used."""
    calls = [ts for ts, name in timeline if name == "llm_call"]
    starts = [ts for ts, name in timeline if name == "run_started"] or [ts for ts, _ in timeline[:1]]
    if not calls or not starts:
        return float(DEFAULT_SECONDS_PER_STEP), False
    working = _working_seconds(timeline, starts[0], calls[-1])
    return (working / len(calls), True) if working > 0 else (float(DEFAULT_SECONDS_PER_STEP), False)


def _remaining_calls(calls: int, step_count: int | None, max_steps: int | None) -> int:
    expected = max(TYPICAL_LLM_CALLS - calls, 1)
    if not max_steps or max_steps <= 0:
        return expected
    # runs.step_count is written only when the run pauses or finishes, so it lags while the run works; every step
    # (invalid turns included) logs one llm_call, so the event count is the live value when it is higher.
    used = max(step_count or 0, calls)
    window_left = max_steps - used % max_steps  # each step_limit approval grants another max_steps
    return max(min(expected, window_left), 1)


def _span(seconds: float) -> str:
    seconds = round(seconds)
    if seconds < 1:
        return "under 1 s"
    return f"{seconds} s" if seconds < 60 else f"{round(seconds / 60)} min"


def _calls_text(count: int) -> str:
    return f"{count} more LLM call{'s' if count != 1 else ''}"


def estimate_eta(events: list[dict[str, Any]], status: str, step_count: int | None, max_steps: int | None,
                 now: datetime, created_at: str | datetime | None = None) -> Eta:
    timeline = _timeline(events)
    if status == "completed":
        start = created_at or (timeline[0][0] if timeline else None)
        end = timeline[-1][0] if timeline else None
        return Eta(None, None, f"Finished in {fmt.duration(start, end)}")
    if status in ("rejected", "failed"):
        return Eta(None, None, "Stopped" if status == "rejected" else "Failed")
    calls = sum(1 for _, name in timeline if name == "llm_call")
    pace, measured = _pace(timeline)
    remaining = _remaining_calls(calls, step_count, max_steps)
    if status == "awaiting_approval":
        return Eta(None, None, "Paused for review",
                   f"About {_calls_text(remaining)}, roughly {_span(remaining * pace)}, after approval", remaining)
    since_last = (now - timeline[-1][0]).total_seconds() if timeline else 0.0
    seconds = max(round(remaining * pace - min(max(since_last, 0.0), pace)), 1)
    done = f"{calls} of about {TYPICAL_LLM_CALLS}" if calls < TYPICAL_LLM_CALLS else str(calls)
    basis = (f"{done} LLM calls done, {_span(pace)} per call so far" if measured
             else f"No LLM call yet; assuming {DEFAULT_SECONDS_PER_STEP} s per call")
    return Eta(seconds, now + timedelta(seconds=seconds), f"About {_span(seconds)} left", basis, remaining)


def eta_text(eta: Eta, tz_name: str | None) -> str:
    """The ETA label plus the finish clock time in the viewer's time zone, when there is one."""
    if eta.finish_at is None:
        return eta.label
    try:
        tz = ZoneInfo(tz_name) if tz_name else UTC
    except (ZoneInfoNotFoundError, ValueError):
        tz = UTC
    return f"{eta.label} · done around {eta.finish_at.astimezone(tz):%H:%M}"


# SVG ---------------------------------------------------------------------------------------------------
STYLESHEET = (Path(__file__).parent / "assets" / "mindmap.css").read_text(encoding="utf-8")
VIEW_W, VIEW_H = 760, 420
NODE_W, NODE_H = 156, 64
WRAP = 22  # characters per task line at 11 px in a 156 px node
POSITIONS: dict[str, tuple[int, int]] = {
    "task": (8, 178), "supervisor": (204, 178), "researcher": (400, 20), "operator": (400, 125),
    "human_review": (400, 230), "finalize": (400, 336), "tools": (596, 72),
}
EDGES = (("task", "supervisor"), ("supervisor", "researcher"), ("supervisor", "operator"),
         ("supervisor", "human_review"), ("supervisor", "finalize"), ("researcher", "tools"), ("operator", "tools"))
TAGS = {"active": "Working", "done": "✓ Done", "waiting": "Waiting", "failed": "Stopped", "idle": ""}


def _lines(text: str, width: int = WRAP, count: int = 2) -> list[str]:
    lines = textwrap.wrap(fmt.one_line(text, width * (count + 1)), width)
    if len(lines) > count:
        lines = [*lines[: count - 1], fmt.one_line(" ".join(lines[count - 1:]), width)]
    return lines


def _edge(parent: str, child: str, agent_map: AgentMap) -> str:
    (px, py), (cx, cy) = POSITIONS[parent], POSITIONS[child]
    x1, y1, x2, y2 = px + NODE_W, py + NODE_H // 2, cx, cy + NODE_H // 2
    into_active = child == agent_map.active_key and (child != "tools" or parent == agent_map.via)
    state = agent_map.node(child).state
    css = "mm-edge" + (" mm-edge-active" if into_active else " mm-edge-done" if state == "done" else "")
    css += " mm-edge-waiting" if into_active and state == "waiting" else ""
    return f'<path class="{css}" d="M{x1} {y1} C{x1 + 40} {y1}, {x2 - 40} {y2}, {x2} {y2}"/>'


def _node_svg(node: MapNode) -> str:
    x, y = POSITIONS[node.key]
    root = " mm-root" if node.key == "task" else ""
    tspans = "".join(
        f'<tspan x="{x + 12}" dy="{0 if i == 0 else 14}">{html.escape(line)}</tspan>'
        for i, line in enumerate(_lines(node.task))
    )
    tag = node.tag or TAGS.get(node.state, "")
    return (
        f'<g class="mm-node{root} mm-{node.state}" data-node="{node.key}">'
        f'<rect class="mm-halo" x="{x - 3}" y="{y - 3}" width="{NODE_W + 6}" height="{NODE_H + 6}" rx="15" ry="15"/>'
        f'<rect class="mm-box" x="{x}" y="{y}" width="{NODE_W}" height="{NODE_H}" rx="12" ry="12"/>'
        f'<text class="mm-label" x="{x + 12}" y="{y + 22}">{html.escape(node.label)}</text>'
        f'<text class="mm-tag" x="{x + NODE_W - 10}" y="{y + 22}" text-anchor="end">{html.escape(tag)}</text>'
        f'<text class="mm-task" x="{x + 12}" y="{y + 40}">{tspans}</text>'
        "</g>"
    )


def render_svg(agent_map: AgentMap, theme: str | None = "light") -> str:
    """A self-contained SVG: the task at the root, then the Supervisor and the nodes it hands work to.

    The console shows it as an image (``st.image``), so it carries its own stylesheet and theme class; an image
    never runs scripts, and every piece of text is escaped here anyway.
    """
    edges = "".join(_edge(parent, child, agent_map) for parent, child in EDGES)
    nodes = "".join(_node_svg(node) for node in agent_map.nodes)
    scheme = "mm-dark" if theme == "dark" else "mm-light"
    return (
        f'<svg class="mm-map {scheme}" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {VIEW_W} {VIEW_H}" '
        f'width="100%" preserveAspectRatio="xMidYMid meet" role="img" aria-label="Agent map">'
        f"<title>Agent map. {html.escape(agent_map.headline)}</title>"
        f"<style>{STYLESHEET}</style>"
        f'<g class="mm-edges">{edges}</g><g class="mm-nodes">{nodes}</g>'
        "</svg>"
    )
