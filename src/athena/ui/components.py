"""Shared helpers for the console: asset paths and time display in the viewer's time zone."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import streamlit as st

from athena.preferences import UserPreferences
from athena.ui import format as fmt

ASSETS = Path(__file__).parent / "assets"


def timezone() -> str | None:
    try:
        return st.context.timezone
    except Exception:  # noqa: BLE001 - not available outside a browser session (tests)
        return None


def when(value: Any, prefs: UserPreferences) -> str:
    return fmt.when(value, prefs.time_format, timezone())
