"""Sign-in surfaces without a stack (AppTest): the access-token form and the Google buttons."""

from __future__ import annotations

from streamlit.testing.v1 import AppTest

AUTH = {"client_id": "id", "client_secret": "secret", "cookie_secret": "c" * 40,
        "redirect_uri": "http://localhost:8501/oauth2callback",
        "server_metadata_url": "https://accounts.google.com/.well-known/openid-configuration"}


def _token_form() -> None:
    from athena.ui import session, sign_in

    original = session.sign_in
    session.sign_in = lambda token: "That token was not accepted."  # no API call
    try:
        sign_in.token_form()
    finally:
        session.sign_in = original


def _google_buttons() -> None:
    import streamlit as st

    from athena.ui import sign_in

    sign_in.google_button("google-sign-in")
    st.text("rendered")


def test_a_rejected_token_is_reported_under_the_token_form():
    at = AppTest.from_function(_token_form, default_timeout=30).run()
    at.text_input(key="sign_in_token").input("not-a-real-token")
    at.button(key="sign-in").click().run()
    assert not at.exception, at.exception
    assert [e.value for e in at.error] == ["That token was not accepted."]


def test_the_google_button_needs_a_complete_auth_section():
    at = AppTest.from_function(_google_buttons, default_timeout=30).run()
    assert not at.exception, at.exception
    assert not [b for b in at.button if b.key == "google-sign-in"]

    at = AppTest.from_function(_google_buttons, default_timeout=30)
    at.secrets["auth"] = {**AUTH, "client_secret": ""}
    assert not [b for b in at.run().button if b.key == "google-sign-in"]

    at = AppTest.from_function(_google_buttons, default_timeout=30)
    at.secrets["auth"] = AUTH
    assert [b for b in at.run().button if b.key == "google-sign-in"]
