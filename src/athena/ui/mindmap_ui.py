"""The agent map panel on the run page: a live mind map of who is working now, on what, and the estimated finish.

While the run is active the panel is a fragment that re-fetches GET /runs/{id} every ``MAP_REFRESH_SECONDS``,
independent of the user's auto-refresh preference, and reruns the whole page once the run stops working (review,
done, failed) so the review bar or the final answer appears and polling ends. The SVG comes from
``mindmap.render_svg``, which escapes all text, and is shown as an image in the viewer's light or dark theme; the
status line repeats it as plain text with ``st.text``.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import streamlit as st

from athena.ui import format as fmt
from athena.ui import mindmap, session
from athena.ui.client import ApiError
from athena.ui.components import timezone

MAP_REFRESH_SECONDS = 2
_LAST = "agent_map_last"  # the last run detail the map fetched, kept for when the API is briefly unreachable


def panel(run_id: str, detail: dict[str, Any]) -> None:
    if detail.get("status") in fmt.ACTIVE:
        st.fragment(_live, run_every=MAP_REFRESH_SECONDS)(run_id, detail)
    else:
        _draw(detail)


def _live(run_id: str, detail: dict[str, Any]) -> None:
    latest, problem = _fetch(run_id, detail)
    if latest.get("status") not in fmt.ACTIVE:
        st.rerun()  # the run paused or finished: show the full page and stop polling
    _draw(latest, problem)


def _fetch(run_id: str, detail: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
    try:
        with session.api() as client:
            latest = client.run(run_id)
    except ApiError as exc:
        cached = st.session_state.get(_LAST)
        last = cached if cached and cached.get("id") == detail.get("id") else detail
        return last, f"Could not refresh the map (HTTP {exc.status}). Showing the last update."
    st.session_state[_LAST] = latest
    return latest, None


def _theme() -> str | None:
    try:
        return st.context.theme.type
    except Exception:  # noqa: BLE001 - not available outside a browser session (tests)
        return None


def _draw(detail: dict[str, Any], problem: str | None = None) -> None:
    agent_map = mindmap.build_map(detail, datetime.now(UTC))
    active = agent_map.active
    with st.container(border=True, key="agent-map-panel"):
        # An image, not st.html: Streamlit's sanitizer drops inline SVG, and an image can never run script.
        st.image(mindmap.render_svg(agent_map, _theme()), width="stretch")
        with st.container(horizontal=True, vertical_alignment="center", gap="small"):
            st.markdown(active.icon if active else fmt.status_meta(str(detail.get("status"))).icon, width="content")
            st.text(agent_map.headline, width="stretch")  # holds the task or delegate instructions: untrusted
        eta = agent_map.eta
        basis = f" · {eta.basis}" if eta.basis else ""
        st.caption(f":material/schedule: {mindmap.eta_text(eta, timezone())}{basis}")
        if problem:
            st.caption(f":material/sync_problem: {problem}")
