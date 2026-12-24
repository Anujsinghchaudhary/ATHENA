"""The live preview panel (athena.ui.preview_panel) and its place beside the chat on the run page.

Everything runs in Streamlit's AppTest; the run page gets a fake API client, so no stack is needed.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from streamlit.testing.v1 import AppTest

from athena.ui import preview, session

RUN_PAGE = Path(__file__).resolve().parents[2] / "src" / "athena" / "ui" / "views" / "run.py"
NOW = datetime(2026, 12, 24, 12, 0, tzinfo=UTC).isoformat()
PAGE = "<!doctype html>\n<html><body><h1 id='t'>Hi</h1></body></html>"
HTML_ANSWER = f"Here is the page:\n```html\n{PAGE}\n```\nOpen the preview."


def frames(at: AppTest) -> list[str]:
    return [f.proto.srcdoc for f in at.get("iframe")]


def infos(at: AppTest) -> list[str]:
    return [i.value for i in at.info]


# The panel on its own ------------------------------------------------------------------------------------
def panel_page(replies: list[str]) -> None:
    from athena.ui import preview, preview_panel

    preview_panel.render_preview_panel(preview.collect_artifacts(replies), scope="run-1")


def open_panel(*replies: str) -> AppTest:
    at = AppTest.from_function(panel_page, kwargs={"replies": list(replies)}, default_timeout=30)
    at.run()
    assert not at.exception, at.exception
    return at


def test_a_page_runs_in_the_sandbox_and_its_code_is_one_tab_away():
    at = open_panel(HTML_ANSWER)
    assert [t.label for t in at.tabs] == ["Preview", "Code"]
    (document,) = frames(at)
    (artifact,) = preview.collect_artifacts([HTML_ANSWER])
    assert document == preview.build_sandbox_document(artifact, reload=0)
    assert 'sandbox="allow-scripts"' in document
    assert [c.value for c in at.code] == [PAGE]
    assert not at.get("selectbox")  # one artifact: nothing to choose
    (download,) = at.get("download_button")
    assert download.proto.label == "Download .html"


def test_reload_starts_the_page_over():
    at = open_panel(HTML_ANSWER)
    before = frames(at)
    at.button(key="preview-reload").click().run()
    after = frames(at)
    assert before != after
    assert "<!-- reload 1 -->" in after[0]


def test_python_is_shown_as_code_and_never_run():
    at = open_panel("```python\nimport os\nos.remove('x')\n```")
    assert not frames(at)
    assert infos(at) == [
        "Live preview is not available for this language. Running generated code requires a sandbox."]
    assert [c.value for c in at.code] == ["import os\nos.remove('x')"]
    assert not at.get("download_button")


def test_a_page_over_the_size_cap_is_not_run():
    big = "<p>" + "x" * preview.MAX_PREVIEW_CHARS + "</p>"
    at = open_panel(f"```html\n{big}\n```")
    assert not frames(at)
    assert infos(at) == ["This page is too large to preview live (over 200,000 characters). Download it from "
                         "the Code tab to open it in your browser."]
    assert at.get("download_button")


def test_with_several_artifacts_the_latest_is_shown_and_others_can_be_picked():
    at = open_panel("```html\n<p>one</p>\n```", "```svg\n<svg></svg>\n```", "```python\nx = 1\n```")
    choice = at.selectbox(key="preview_artifact")
    assert choice.options == ["HTML · reply 1", "SVG · reply 2", "Python · reply 3"]
    assert choice.value == "Python · reply 3"
    choice.set_value("HTML · reply 1").run()
    assert not at.exception, at.exception
    (document,) = frames(at)
    assert "&lt;p&gt;one&lt;/p&gt;" in document


def test_a_new_artifact_moves_the_panel_to_it():
    at = AppTest.from_function(panel_page, kwargs={"replies": ["```html\n<p>one</p>\n```",
                                                               "```html\n<p>two</p>\n```"]}, default_timeout=30)
    at.run()
    at.selectbox(key="preview_artifact").set_value("HTML · reply 1").run()
    assert at.selectbox(key="preview_artifact").value == "HTML · reply 1"
    at.run()  # a rerun with nothing new keeps the reader's choice
    assert at.selectbox(key="preview_artifact").value == "HTML · reply 1"
    at.kwargs["replies"] = [*at.kwargs["replies"], "```svg\n<svg></svg>\n```"]
    at.run()
    assert not at.exception, at.exception
    assert at.selectbox(key="preview_artifact").value == "SVG · reply 3"


# The run page --------------------------------------------------------------------------------------------
def run_detail(final_answer: str, status: str = "completed", events: list[dict[str, Any]] | None = None) -> dict:
    return {
        "id": "run-1", "task": "Build me a landing page", "status": status, "created_by": "alice",
        "created_at": NOW, "provider": "anthropic", "model": "claude", "step_count": 2, "max_steps": 12,
        "tool_executions": [], "pending_escalation": None, "final_answer": final_answer if status != "running" else None,
        "events": events if events is not None else [
            {"id": 1, "ts": NOW, "actor": "worker", "event": "run_started", "data": {}},
            {"id": 2, "ts": NOW, "actor": "agent:supervisor", "event": "llm_call",
             "data": {"agent": "supervisor", "tool_calls": [{"name": "finish", "arguments": {}}]}},
            {"id": 3, "ts": NOW, "actor": "worker", "event": "run_completed", "data": {"final_answer": final_answer}},
        ],
    }


class FakeApi:
    def __init__(self, detail: dict[str, Any]) -> None:
        self.detail = detail

    @contextmanager
    def __call__(self) -> Iterator[FakeApi]:
        yield self

    def runs(self, **_: Any) -> list[dict[str, Any]]:
        return []

    def run(self, _run_id: str) -> dict[str, Any]:
        return self.detail


def open_run(monkeypatch: pytest.MonkeyPatch, detail: dict[str, Any]) -> AppTest:
    monkeypatch.setattr(session, "api", FakeApi(detail))
    at = AppTest.from_file(str(RUN_PAGE), default_timeout=30)
    at.session_state["athena_token"] = "token"
    at.session_state["athena_user"] = {"username": "alice", "kind": "token", "role": "requester",
                                       "is_admin": False, "preferences": {"refresh_seconds": 0}}
    at.query_params["id"] = "run-1"
    at.run()
    assert not at.exception, at.exception
    return at


def test_an_html_answer_opens_the_preview_beside_the_chat(monkeypatch):
    at = open_run(monkeypatch, run_detail(HTML_ANSWER))
    assert [round(c.weight, 2) for c in at.columns[:2]] == [0.6, 0.4]
    conversation, side = at.columns[0], at.columns[1]
    assert [t.label for t in side.tabs] == ["Preview", "Code"]
    assert len(side.get("iframe")) == 1
    assert any("Here is the page:" in t.value for t in conversation.text)
    assert not side.text or all("Here is the page:" not in t.value for t in side.text)
    assert [c.key for c in at.get("chat_input")] == ["reply"]


def test_a_plain_answer_keeps_the_single_column_chat(monkeypatch):
    at = open_run(monkeypatch, run_detail("The ticket is open and the channel was told."))
    assert not at.columns
    assert not at.tabs
    assert not frames(at)
    assert [c.key for c in at.get("chat_input")] == ["reply"]


def test_the_users_own_html_is_never_previewed(monkeypatch):
    detail = run_detail("Done, nothing to show.")
    detail["task"] = "```html\n<script>alert(1)</script>\n```"
    at = open_run(monkeypatch, detail)
    assert not frames(at)
    assert not at.columns


def test_a_running_run_previews_the_report_that_has_arrived(monkeypatch):
    events = [
        {"id": 1, "ts": NOW, "actor": "worker", "event": "run_started", "data": {}},
        {"id": 2, "ts": NOW, "actor": "agent:researcher", "event": "llm_call",
         "data": {"agent": "researcher", "text": "Draft:\n```svg\n<svg><rect width='4' height='4'/></svg>\n```"}},
    ]
    at = open_run(monkeypatch, run_detail("", status="running", events=events))
    (document,) = frames(at)
    assert "&lt;rect" in document
