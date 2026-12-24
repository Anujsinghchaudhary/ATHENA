"""Model picker logos: one static SVG per company, turned into CSS mask rules keyed on picker widget classes."""

from __future__ import annotations

import base64
import re

from athena.providers.capabilities import COMPANIES
from athena.ui import format as fmt
from athena.ui import logos


def test_every_company_and_auto_has_a_logo_file():
    for name in (*COMPANIES, "auto"):
        svg = (logos.LOGOS / f"{name}.svg").read_text(encoding="utf-8")
        assert svg.lstrip().startswith("<svg") and "<script" not in svg.lower()


def test_css_masks_rows_by_company_and_colors_by_tier():
    css = logos.css()
    for name in COMPANIES:
        assert f'[class*="st-key-model-opt-free-{name}-"]' in css
        assert f'[class*="st-key-model-opt-paid-{name}-"]' in css
    assert ".st-key-model-opt-auto" in css
    assert "var(--athena-free)" in css and "var(--athena-paid)" in css
    # Data URIs decode back to the shipped files: no other content gets into the stylesheet.
    for encoded in re.findall(r"data:image/svg\+xml;base64,([A-Za-z0-9+/=]+)", css):
        assert base64.b64decode(encoded).lstrip().startswith(b"<svg")


def test_css_selectors_match_the_picker_keys():
    css = logos.css()
    key = fmt.model_option_key({"ref": "anthropic", "tier": "free", "company": "anthropic"})
    assert f'[class*="st-key-{key.rsplit("-", 1)[0]}-"]' in css
    assert logos.picker_key({"tier": "paid", "company": "groq"}) == "composer-model-paid-groq"
    assert logos.picker_key({"tier": "x", "company": "<b>"}) == "composer-model-paid-generic"
    assert logos.picker_key(None) == "composer-model-free-auto"
    assert '[class*="st-key-composer-model-paid-groq"]' in css
