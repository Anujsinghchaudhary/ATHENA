"""The console stylesheet: the chat bar's liquid glass styling and its fallbacks."""

from __future__ import annotations

import re
from pathlib import Path

CSS = (Path(__file__).resolve().parents[2] / "src" / "athena" / "ui" / "assets" / "chat.css").read_text(encoding="utf-8")
CODE = re.sub(r"/\*.*?\*/", "", CSS, flags=re.DOTALL)  # comments removed, so braces in prose do not count


def block(prelude: str) -> str:
    """The body of the first at-rule or rule whose prelude starts with `prelude`, nested blocks included."""
    start = CODE.index(prelude)
    i = CODE.index("{", start) + 1
    depth = 1
    for j in range(i, len(CODE)):
        depth += {"{": 1, "}": -1}.get(CODE[j], 0)
        if depth == 0:
            return CODE[i:j]
    raise AssertionError(f"unclosed block: {prelude}")


def test_braces_balance():
    depth = 0
    for ch in CODE:
        depth += {"{": 1, "}": -1}.get(ch, 0)
        assert depth >= 0
    assert depth == 0


def test_glass_applies_only_where_backdrop_filter_is_supported():
    glass = block("@supports (backdrop-filter")
    assert '[data-testid="stChatInput"] > div' in glass
    assert "blur(" in glass and "saturate(" in glass
    assert "-webkit-backdrop-filter" in glass
    assert '[data-testid="stBottom"] > div' in glass  # the bottom bar lets the conversation show through


def test_reduced_transparency_restores_the_opaque_theme_surface():
    reduced = block("@media (prefers-reduced-transparency: reduce)")
    assert "revert-layer" in reduced
    assert "backdrop-filter: none" in reduced


def test_glass_pill_has_a_specular_highlight_and_focus_state():
    assert '[data-testid="stChatInput"] > div::before' in CODE
    assert '[data-testid="stChatInput"] > div:focus-within' in CODE


def test_skills_and_agents_styles_target_the_console_keys():
    assert "border-radius: 999px" in block(".st-key-composer-agent-picker button")
    for selector in ('[class*="st-key-skill-card-"]', '[class*="st-key-agent-card-"]'):
        assert selector in CODE
