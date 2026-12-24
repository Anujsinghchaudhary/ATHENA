"""Who is using the console, their preferences, and one-shot notifications, kept in Streamlit session state.

Visitors start as guests: the console asks the API for a guest session on the first page load, and a reload starts
a new one. When Google sign-in is configured (an ``[auth]`` section in the console's secrets), ``st.login()``
signs people in and the console exchanges the Google ID token once for an ATHENA session. Operators can still paste
an access token from ``create-token``. The session token lives only in this server-side session; it is never
written to the URL, a cookie or the page.
"""

from __future__ import annotations

from typing import Any

import streamlit as st

from athena.preferences import UserPreferences
from athena.ui.client import ApiError, ApiUnavailable, AthenaApi

API_UNREACHABLE = "The ATHENA API is not reachable. Check that the stack is running."
GOOGLE_EXPIRED = "google-expired"  # start() result: the Google sign-in must be renewed
AUTH_KEYS = ("client_id", "client_secret", "cookie_secret", "redirect_uri", "server_metadata_url")

_TOKEN = "athena_token"
_USER = "athena_user"
_FLASH = "athena_flash"
_NOTICE = "athena_notice"


def signed_in() -> bool:
    return bool(st.session_state.get(_TOKEN)) and st.session_state.get(_USER) is not None


# Google sign-in ------------------------------------------------------------------------------------------
def google_configured() -> bool:
    """True when the console's secrets have a complete ``[auth]`` section, so ``st.login()`` works."""
    try:
        auth = st.secrets.get("auth")
    except Exception:  # noqa: BLE001 - no secrets file, or an unreadable one: Google sign-in is off
        return False
    return bool(auth) and all(auth.get(key) for key in AUTH_KEYS)


def google_logged_in() -> bool:
    return google_configured() and bool(st.user.get("is_logged_in"))


def _google_id_token() -> str | None:
    try:
        return st.user.tokens.get("id")
    except Exception:  # noqa: BLE001 - tokens are not exposed (expose_tokens unset)
        return None


# Starting a session -----------------------------------------------------------------------------------------
def _adopt(token: str) -> str | None:
    """Load the user behind ``token`` into the session. Returns an error message, or None."""
    try:
        with AthenaApi(token) as api:
            me = api.me()
    except ApiUnavailable:
        return API_UNREACHABLE
    except ApiError as exc:
        return f"Sign-in failed (HTTP {exc.status})."
    st.session_state[_TOKEN] = token
    st.session_state[_USER] = me
    return None


def start() -> str | None:
    """Sign a new visitor in: as their Google account when logged in with Google, else as a guest.

    Returns None when signed in, ``GOOGLE_EXPIRED`` when the Google sign-in must be renewed, or an error message.
    """
    try:
        with AthenaApi(None) as api:
            if google_logged_in():
                id_token = _google_id_token()
                if not id_token:
                    return "Google sign-in is missing its ID token. Ask the administrator to check the console setup."
                session = api.sign_in_google(id_token)
            else:
                session = api.start_guest()
    except ApiUnavailable:
        return API_UNREACHABLE
    except ApiError as exc:
        if exc.status == 401 and "expired" in exc.detail:
            return GOOGLE_EXPIRED
        if exc.status in (401, 503):  # an invalid ID token, or Google sign-in off or unavailable on the API
            return f"Google sign-in did not work: {exc.detail}."
        return f"Could not start a session (HTTP {exc.status})."
    return _adopt(session["token"])


def sign_in(token: str) -> str | None:
    """Switch to a pasted access token. Returns an error message, or None when signed in."""
    token = token.strip()
    if not token:
        return "Enter your access token."
    try:
        with AthenaApi(token) as api:
            me = api.me()
    except ApiUnavailable:
        return API_UNREACHABLE
    except ApiError as exc:
        if exc.status in (401, 403):
            return "That token was not accepted. Check it, or ask an administrator for a new one."
        return f"Sign-in failed (HTTP {exc.status})."
    _end_api_session()
    # A different person now: drop the guest's widget state (selected model, search, drafts) with the session.
    for key in list(st.session_state.keys()):
        del st.session_state[key]
    st.session_state[_TOKEN] = token
    st.session_state[_USER] = me
    return None


def _end_api_session() -> None:
    """Revoke the current console session (guest or Google). Best effort: the session expires anyway."""
    token = st.session_state.get(_TOKEN)
    if not token:
        return
    try:
        with AthenaApi(token) as api:
            api.end_session()
    except ApiError:
        pass


def _clear(notice: str | None) -> None:
    """Forget the session; the next run starts one again (start())."""
    for key in list(st.session_state.keys()):
        del st.session_state[key]
    if notice:
        st.session_state[_NOTICE] = notice


def sign_out(notice: str | None = None) -> None:
    """End the session. The next page load starts a new guest session; Google users are logged out of Google."""
    was_google = kind() == "google" if signed_in() else False
    _end_api_session()
    _clear(notice)
    if was_google and google_logged_in():
        st.logout()


def pop_notice() -> str | None:
    return st.session_state.pop(_NOTICE, None)


# The current user ---------------------------------------------------------------------------------------
def user() -> dict[str, Any]:
    return st.session_state[_USER]


def kind() -> str:
    """'guest', 'google' or 'token' (a pasted access token)."""
    return user().get("kind", "token")


def is_guest() -> bool:
    return kind() == "guest"


def is_admin() -> bool:
    return bool(user().get("is_admin"))


def can_decide(run: dict[str, Any]) -> bool:
    """The run's creator and admins may approve or reject it (the API enforces the same rule)."""
    return is_admin() or run.get("created_by") == user().get("username")


def display_name() -> str:
    me = user()
    if kind() == "guest":
        return "Guest"
    return me.get("display_name") or me["username"]


def quota() -> dict[str, Any] | None:
    return user().get("quota")


def refresh_user() -> None:
    """Re-read /me, for example after a run used one of today's free runs."""
    try:
        with api() as client:
            st.session_state[_USER] = client.me()
    except ApiError:
        pass


def prefs() -> UserPreferences:
    return UserPreferences.model_validate(user().get("preferences") or {})


def set_prefs(preferences: dict[str, Any]) -> None:
    st.session_state[_USER] = {**user(), "preferences": preferences}


def api() -> AthenaApi:
    return AthenaApi(st.session_state[_TOKEN])


# Messages -----------------------------------------------------------------------------------------------
def flash(message: str, icon: str = ":material/check_circle:") -> None:
    """Show a toast on the next run (survives st.rerun and st.switch_page)."""
    st.session_state[_FLASH] = (message, icon)


def show_flash() -> None:
    message = st.session_state.pop(_FLASH, None)
    if message:
        st.toast(message[0], icon=message[1])


def handle_api_error(exc: ApiError) -> None:
    """Render an API failure. An expired or revoked session starts over."""
    if exc.status == 401:
        # Not a sign-out: Google users stay logged in with Google, so start() exchanges the ID token again or
        # shows the "sign-in has expired" screen; everyone else continues as a new guest.
        _clear("Your session ended.")
        st.rerun()
    if isinstance(exc, ApiUnavailable):
        st.error("The ATHENA API is not reachable right now.", icon=":material/cloud_off:")
        return
    if exc.status == 429:
        st.warning(exc.detail, icon=":material/hourglass_top:")
        return
    if exc.status == 404:
        st.warning("Not found. It may have been removed, or the link is wrong.", icon=":material/search_off:")
    elif exc.status == 403:
        st.warning("You are not allowed to do this.", icon=":material/lock:")
    else:
        st.error(f"The API returned an error (HTTP {exc.status}).", icon=":material/error:")
    st.text(exc.detail)
