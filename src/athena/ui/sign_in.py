"""Sign-in surfaces. Visitors use the console as guests at once; these offer Google sign-in and access tokens."""

from __future__ import annotations

import streamlit as st

from athena.ui import session
from athena.ui.components import ASSETS


def _card(title: str) -> None:
    st.image(str(ASSETS / "mark.svg"), width=56)
    st.markdown(f"## {title}")


def render_unavailable(problem: str) -> None:
    """Shown when no session could be started (for example while the API is still starting)."""
    st.space("xxlarge")
    with st.container(key="sign-in-card"):  # keyed so CSS renders it as a centered card
        _card("ATHENA is not ready")
        st.error(problem, icon=":material/cloud_off:")
        if st.button("Try again", key="retry-sign-in", type="primary", icon=":material/refresh:"):
            st.rerun()
        if session.google_logged_in() and st.button("Continue as guest", key="continue-as-guest"):
            st.logout()  # the next page load starts a guest session


def render_google_expired() -> None:
    """Google ID tokens last about an hour; after that the console needs a fresh Google sign-in."""
    st.space("xxlarge")
    with st.container(key="sign-in-card"):
        _card("Your Google sign-in has expired")
        st.caption("Sign in again to keep your history, or continue as a guest.")
        if st.button("Sign in with Google", key="google-sign-in-again", type="primary", width="stretch",
                     icon=":material/login:"):
            st.login()
        if st.button("Continue as guest", key="continue-as-guest", width="stretch"):
            st.logout()


def google_button(key: str) -> None:
    """A Google sign-in button, shown only when the console has Google OAuth configured."""
    if not session.google_configured():
        return
    if st.button("Sign in with Google", key=key, icon=":material/login:", width="stretch"):
        st.login()


def token_form() -> None:
    """Sign in with an access token from ``create-token`` (operators, scripts, tests)."""
    with st.expander("Use an access token", icon=":material/key:"):
        with st.form("sign_in_form", border=False):
            st.text_input("Access token", type="password", key="sign_in_token", placeholder="Paste your token")
            submitted = st.form_submit_button("Continue", type="primary", width="stretch", key="sign-in")
        if submitted:
            problem = session.sign_in(st.session_state.get("sign_in_token") or "")
            if problem:
                st.error(problem, icon=":material/error:")
            else:
                st.rerun()
        st.caption("An administrator issues tokens with python -m athena.cli create-token.")


def guest_banner() -> None:
    with st.container(key="guest-banner", horizontal=True, vertical_alignment="center"):
        st.caption(":material/person: You're using ATHENA as a guest. Your runs disappear when you reload or close "
                   "this tab.", width="stretch")
        if session.google_configured():
            with st.container(width=220):
                st.caption("Sign in with Google to keep your history")
                google_button("google-sign-in")
