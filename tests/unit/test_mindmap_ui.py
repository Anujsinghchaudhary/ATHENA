"""The agent map panel's live refresh: fallback on errors, stopping on fatal errors, and the rerun when a run pauses.

The panel runs in Streamlit's AppTest with a fake API client, so no stack is needed.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

import pytest
from streamlit.testing.v1 import AppTest

from athena.ui import mindmap_ui, session
from athena.ui.client import ApiError, ApiUnavailable

NOW = datetime(2026, 12, 23, 12, 0, tzinfo=UTC).isoformat()


def run(status: str) -> dict[str, Any]:
    events = [{"id": 1, "ts": NOW, "actor": "worker", "event": "run_started", "data": {}}]
    if status == "awaiting_approval":
        events.append({"id": 2, "ts": NOW, "actor": "worker", "event": "approval_requested",
                       "data": {"kind": "tool_approval", "agent": "operator"}})
    return {"id": "run-1", "task": "Find out why", "status": status, "step_count": 0, "max_steps": 12,
            "created_at": NOW, "pending_escalation": None, "events": events}


class FakeApi:
    """Answers GET /runs/{id} from a script of results; an exception in the script is raised instead."""

    def __init__(self, *results: dict[str, Any] | ApiError) -> None:
        self.results = list(results)
        self.calls = 0

    @contextmanager
    def __call__(self) -> Iterator[FakeApi]:
        yield self

    def run(self, _run_id: str) -> dict[str, Any]:
        result = self.results[min(self.calls, len(self.results) - 1)]
        self.calls += 1
        if isinstance(result, ApiError):
            raise result
        return result


def page() -> None:
    """A run page reduced to what the panel needs: fetch the run like views/run.py, then draw the map."""
    import streamlit as st

    from athena.ui import mindmap_ui, session
    from athena.ui.client import ApiError

    try:
        with session.api() as client:
            detail = client.run("run-1")
    except ApiError as exc:
        session.handle_api_error(exc)
        st.stop()
    mindmap_ui.panel("run-1", detail)


def open_page(monkeypatch: pytest.MonkeyPatch, fake: FakeApi) -> AppTest:
    monkeypatch.setattr(session, "api", fake)
    at = AppTest.from_function(page, default_timeout=30)
    at.run()
    assert not at.exception, at.exception
    return at


def captions(at: AppTest) -> list[str]:
    return [c.value for c in at.caption]


@pytest.mark.parametrize(
    ("exc", "note"),
    [(ApiUnavailable("connection refused"), "Could not refresh the map: the API is unreachable. Showing the last update."),
     (ApiError(502, "bad gateway"), "Could not refresh the map (HTTP 502). Showing the last update."),
     (ApiError(401, "expired"), None), (ApiError(403, "forbidden"), None), (ApiError(404, "gone"), None)],
)
def test_refresh_note(exc, note):
    assert mindmap_ui.refresh_note(exc) == note


def test_an_unreachable_api_keeps_the_last_map_with_a_note(monkeypatch):
    at = open_page(monkeypatch, FakeApi(run("running"), ApiUnavailable("connection refused")))
    assert at.get("image")
    assert any("the API is unreachable" in c for c in captions(at))
    assert not any("HTTP 0" in c for c in captions(at))


def test_a_lost_permission_stops_the_live_map(monkeypatch):
    fake = FakeApi(run("running"), ApiError(403, "forbidden"))
    at = open_page(monkeypatch, fake)
    assert fake.calls == 3  # page, fragment (403: rerun the page), page again (shows the error and stops)
    assert not at.get("image")
    assert [w.value for w in at.warning] == ["Your role does not allow this action."]


def test_the_map_reruns_the_page_once_the_run_pauses(monkeypatch):
    fake = FakeApi(run("running"), run("awaiting_approval"))
    at = open_page(monkeypatch, fake)
    assert fake.calls == 3  # page, fragment (paused: rerun the page), page again (static map, no polling)
    assert any("Paused for review" in c for c in captions(at))
