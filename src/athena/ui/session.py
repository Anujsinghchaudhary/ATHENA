"""Who is signed in, their preferences, and one-shot notifications, kept in Streamlit session state.

The token lives only in this server-side session. It is never written to the URL, a cookie or the page.
When ``ATHENA_CONSOLE_TOKEN_FILE`` is set, the console signs in with that token itself and never asks for one.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import streamlit as st

from athena.console_token import read_token
from athena.preferences import UserPreferences
from athena.ui.client import ApiError, ApiUnavailable, AthenaApi

CONSOLE_TOKEN_ENV = "ATHENA_CONSOLE_TOKEN_FILE"
API_UNREACHABLE = "The ATHENA API is not reachable. Check that the stack is running."

_TOKEN = "athena_token"
_USER = "athena_user"
_AUTO = "athena_auto_sign_in"
_FLASH = "athena_flash"
_NOTICE = "athena_notice"


def signed_in() -> bool:
    return bool(st.session_state.get(_TOKEN)) and st.session_state.get(_USER) is not None


def sign_in(token: str) -> str | None:
    """Check the token against the API. Returns an error message, or None when signed in."""
    token = token.strip()
    if not token:
        return "Enter your API token."
    try:
        with AthenaApi(token) as api:
            me = api.me()
    except ApiUnavailable:
        return API_UNREACHABLE
    except ApiError as exc:
        if exc.status in (401, 403):
            return "That token was not accepted. Check it, or ask an administrator for a new one."
        return f"Sign-in failed (HTTP {exc.status})."
    st.session_state[_TOKEN] = token
    st.session_state[_USER] = me
    return None


def automatic_sign_in_configured() -> bool:
    """True when the console signs people in itself (Docker Compose sets ATHENA_CONSOLE_TOKEN_FILE)."""
    return bool(os.environ.get(CONSOLE_TOKEN_ENV))


def is_automatic() -> bool:
    """True when this session was signed in by the console, not by a pasted token."""
    return bool(st.session_state.get(_AUTO))


def automatic_sign_in() -> str | None:
    """Sign in with the console's own token. Returns an error message, or None when signed in."""
    token = read_token(Path(os.environ[CONSOLE_TOKEN_ENV]))
    if token is None:
        return "The console has no sign-in token yet. Restart the stack so the migrate job creates it."
    problem = sign_in(token)
    if problem is None:
        st.session_state[_AUTO] = True
        return None
    if problem == API_UNREACHABLE:
        return problem
    return "The console's sign-in token was refused. Restart the stack so the migrate job issues a new one."


def sign_out(notice: str | None = None) -> None:
    for key in list(st.session_state.keys()):
        del st.session_state[key]
    if notice:
        st.session_state[_NOTICE] = notice


def pop_notice() -> str | None:
    return st.session_state.pop(_NOTICE, None)


def user() -> dict[str, Any]:
    return st.session_state[_USER]


def can_review() -> bool:
    return bool(user().get("can_review"))


def prefs() -> UserPreferences:
    return UserPreferences.model_validate(user().get("preferences") or {})


def set_prefs(preferences: dict[str, Any]) -> None:
    st.session_state[_USER] = {**user(), "preferences": preferences}


def api() -> AthenaApi:
    return AthenaApi(st.session_state[_TOKEN])


def flash(message: str, icon: str = ":material/check_circle:") -> None:
    """Show a toast on the next run (survives st.rerun and st.switch_page)."""
    st.session_state[_FLASH] = (message, icon)


def show_flash() -> None:
    message = st.session_state.pop(_FLASH, None)
    if message:
        st.toast(message[0], icon=message[1])


def handle_api_error(exc: ApiError) -> None:
    """Render an API failure. An expired or revoked token signs the user out."""
    if exc.status == 401:
        sign_out("Your session ended. Sign in again.")
        st.rerun()
    if isinstance(exc, ApiUnavailable):
        st.error("The ATHENA API is not reachable right now.", icon=":material/cloud_off:")
    elif exc.status == 404:
        st.warning("Not found. It may have been removed, or the link is wrong.", icon=":material/search_off:")
    elif exc.status == 403:
        st.warning("Your role does not allow this action.", icon=":material/lock:")
    else:
        st.error(f"The API returned an error (HTTP {exc.status}).", icon=":material/error:")
    st.text(exc.detail)
