"""Company logos for the model picker, as CSS.

st.html drops inline SVG, so each logo is a data-URI ``mask-image`` on a ``::before`` of the row's button, painted
green for free and blue for paid models. Rows are matched by their widget key class (format.model_option_key),
so the stylesheet holds only the static SVG files shipped in assets/logos and fixed selectors: never user text.
"""

from __future__ import annotations

import base64
from functools import cache
from pathlib import Path
from typing import Any

from athena.providers.capabilities import COMPANIES

LOGOS = Path(__file__).parent / "assets" / "logos"
TIERS = ("free", "paid")


def picker_key(option: dict[str, Any] | None) -> str:
    """Key of the container around the picker's trigger, so it shows the selected model's logo. None: Auto."""
    if option is None:
        return "composer-model-free-auto"
    tier = option.get("tier") if option.get("tier") in TIERS else "paid"
    company = option.get("company") if option.get("company") in COMPANIES else "generic"
    return f"composer-model-{tier}-{company}"


def _data_uri(name: str) -> str:
    encoded = base64.b64encode((LOGOS / f"{name}.svg").read_bytes()).decode("ascii")
    return f'url("data:image/svg+xml;base64,{encoded}")'


def _mask(uri: str) -> str:
    return f"-webkit-mask-image: {uri}; mask-image: {uri};"


@cache
def css() -> str:
    rules = []
    for name in COMPANIES:
        selectors = ", ".join(
            f'[class*="{prefix}{tier}-{name}{tail}"] button::before'
            for tier in TIERS
            for prefix, tail in (("st-key-model-opt-", "-"), ("st-key-composer-model-", ""))
        )
        rules.append(f"{selectors} {{ {_mask(_data_uri(name))} }}")
    auto = _data_uri("auto")
    rules.append(f'.st-key-model-opt-auto button::before, [class*="st-key-composer-model-free-auto"] button::before '
                 f"{{ {_mask(auto)} }}")
    for tier in TIERS:
        rules.append(f'[class*="st-key-model-opt-{tier}-"] button::before, '
                     f'[class*="st-key-composer-model-{tier}-"] button::before '
                     f"{{ background-color: var(--athena-{tier}); }}")
    rules.append(".st-key-model-opt-auto button::before { background-color: var(--athena-free); }")
    return "\n".join(rules)
