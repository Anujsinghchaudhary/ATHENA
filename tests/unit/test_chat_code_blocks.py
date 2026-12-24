"""Fenced code in model output renders as code cards (st.code) while the prose around it stays st.text."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

REFERENCE = (
    "Grid setup:\n\n```js\nconst GRID = 20;          // 20 × 20 cells\n"
    "const CELL = canvas.width / GRID;  // 20 pixels per cell (400px canvas)\n```\n\nDone."
)


def _app(text: str) -> AppTest:
    def page(text: str) -> None:
        from athena.ui import chat

        chat.model_text(text, key="t")

    at = AppTest.from_function(page, kwargs={"text": text})
    at.run(timeout=30)
    assert not at.exception
    return at


def test_code_block_renders_as_a_highlighted_card_between_prose():
    at = _app(REFERENCE)
    assert len(at.code) == 1
    assert at.code[0].value == (
        "const GRID = 20;          // 20 × 20 cells\n"
        "const CELL = canvas.width / GRID;  // 20 pixels per cell (400px canvas)"
    )
    assert at.code[0].language == "javascript"
    texts = [t.value for t in at.text]
    assert texts[0] == "Grid setup:" and texts[-1] == "Done."
    assert "JS" in texts and "JavaScript" in texts  # the card header: badge and language name
    assert not at.markdown  # model text never goes through Markdown


def test_card_is_keyed_for_the_stylesheet():
    at = _app(REFERENCE)
    keys = {getattr(block.proto, "id", "") for block in at.main.children.values()}
    assert any(key.endswith("-code-t-1") for key in keys)  # key "code-<reply key>-<segment number>"


def test_plain_text_renders_without_a_card():
    at = _app("Restart the payments pod.")
    assert not at.code
    assert [t.value for t in at.text] == ["Restart the payments pod."]


def test_unknown_language_is_plain_code_without_a_badge():
    at = _app("```<script>\nalert(1)\n```")
    assert at.code[0].value == "alert(1)"
    assert at.code[0].language in (None, "", "plaintext")
    assert [t.value for t in at.text] == ["Plain text"]


CODE_REPLY = "Run:\n```py\nprint(1)\n```"


def _run(page, **kwargs) -> AppTest:
    at = AppTest.from_function(page, kwargs=kwargs)
    at.run(timeout=30)
    assert not at.exception
    return at


def _card_keys(at: AppTest) -> list[str]:
    keys: list[str] = []

    def walk(node) -> None:
        key = getattr(getattr(node, "proto", None), "id", "") or ""
        if "-code-" in key and "codebar-" not in key and "codebadge-" not in key:
            keys.append(key.rsplit("-code-", 1)[1])
        for child in getattr(node, "children", {}).values():
            walk(child)

    walk(at.main)
    return keys


def test_specialist_report_in_an_assistant_turn_renders_code_cards():
    def page(text: str) -> None:
        from athena.preferences import UserPreferences
        from athena.ui import chat

        event = {"event": "llm_call", "ts": None, "data": {"text": text, "tool_calls": []}}
        chat.assistant_turn({"events": [event]}, UserPreferences(), working=False, position=3)

    at = _run(page, text=CODE_REPLY)
    assert [c.value for c in at.code] == ["print(1)"] and at.code[0].language == "python"
    assert _card_keys(at) == ["report-3-1"]


def test_earlier_answers_render_code_cards_with_unique_keys():
    def page(text: str) -> None:
        from athena.ui import chat

        chat.answer_message(text, key="answer-0")
        chat.answer_message(text, key="answer-1")

    at = _run(page, text=CODE_REPLY)
    assert [c.value for c in at.code] == ["print(1)", "print(1)"]
    assert _card_keys(at) == ["answer-0-1", "answer-1-1"]


@pytest.mark.parametrize("status", ["completed", "rejected"])
def test_final_answer_renders_code_cards(status):
    def page(text: str, status: str) -> None:
        from athena.ui import chat

        chat.final_message({"status": status, "final_answer": text})

    at = _run(page, text=CODE_REPLY, status=status)
    assert [c.value for c in at.code] == ["print(1)"] and at.code[0].language == "python"
    assert "Run:" in [t.value for t in at.text]
    assert _card_keys(at) == ["final-1"]


def test_stylesheet_styles_the_card_in_fixed_dark_colors_with_a_visible_copy_button():
    css = (Path(__file__).resolve().parents[2] / "src" / "athena" / "ui" / "assets" / "chat.css").read_text(
        encoding="utf-8")
    card = '.stChatMessage [class*="st-key-code-"]'
    assert f"{card} {{\n  position: relative;" in css and "background: #0b0b0f;" in css
    assert f'{card} [data-testid="stCode"] > div:last-child {{' in css and "visibility: visible;" in css
    for token, color in (("keyword", "#c084fc"), ("number", "#fb923c"), ("property-access", "#f472b6"),
                         ("comment", "#7c8493")):
        rule = re.search(rf"\.token\.{token}[^{{]*\{{([^}}]*)\}}", css)
        assert rule and color in rule.group(1), token
