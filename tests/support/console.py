"""Open the Streamlit console against the running stack (AppTest), as a guest or with an access token."""

from __future__ import annotations

import os
from typing import Any

from streamlit.testing.v1 import AppTest

from tests.support import stack
from tests.support.paths import REPO_ROOT

UI_SCRIPT = REPO_ROOT / "src" / "athena" / "ui" / "app.py"
HOME_HEADING = "## What should ATHENA look into?"
GUEST_BANNER = "You're using ATHENA as a guest"


def markdown(at: AppTest) -> list[str]:
    return [m.value for m in at.markdown]


def captions(at: AppTest) -> list[str]:
    return [c.value for c in at.caption]


def open_console(token: str | None = None, *, secrets: dict[str, Any] | None = None, timeout: float = 30) -> AppTest:
    """A new browser session: the console starts a guest session; with ``token``, sign in from the account menu."""
    os.environ["ATHENA_API_URL"] = stack.api_url()
    at = AppTest.from_file(str(UI_SCRIPT), default_timeout=timeout)
    for key, value in (secrets or {}).items():
        at.secrets[key] = value
    at.run()
    assert not at.exception, at.exception
    assert HOME_HEADING in markdown(at)
    if token:
        sign_in(at, token)
        assert HOME_HEADING in markdown(at)
    return at


def sign_in(at: AppTest, token: str) -> AppTest:
    at.text_input(key="sign_in_token").input(token)
    at.button(key="sign-in").click().run()
    assert not at.exception, at.exception
    return at


def session_token(at: AppTest) -> str:
    """The console's API session token (a guest's, here), to check its runs through the API."""
    return at.session_state["athena_token"]
