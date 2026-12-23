"""The sign-in card shown to signed-out users on every page (deep links survive sign-in)."""

from __future__ import annotations

import streamlit as st

from athena.ui import session
from athena.ui.components import ASSETS

TOKEN_COMMAND = "docker compose exec api python -m athena.cli create-token --username <you> --role reviewer"


def render_unavailable(problem: str) -> None:
    """Shown when the console's automatic sign-in fails (for example while the API is still starting)."""
    st.space("xxlarge")
    with st.container(key="sign-in-card"):  # keyed so CSS renders it as a centered card
        st.image(str(ASSETS / "mark.svg"), width=56)
        st.markdown("## ATHENA is not ready")
        st.error(problem, icon=":material/cloud_off:")
        if st.button("Try again", key="retry-sign-in", type="primary", icon=":material/refresh:"):
            st.rerun()


def render() -> None:
    notice = session.pop_notice()
    st.space("xxlarge")
    with st.container(key="sign-in-card"):  # keyed so CSS renders it as a centered card
        st.image(str(ASSETS / "mark.svg"), width=56)
        st.markdown("## Welcome to ATHENA")
        st.caption("Agents investigate and propose actions. People decide what runs.")
        if notice:
            st.info(notice, icon=":material/info:")
        with st.form("sign_in_form", border=False):
            st.text_input("API token", type="password", key="sign_in_token", placeholder="Paste your token")
            submitted = st.form_submit_button("Continue", type="primary", width="stretch", key="sign-in")
        if submitted:  # inside the card, directly under Continue
            problem = session.sign_in(st.session_state.get("sign_in_token") or "")
            if problem:
                st.error(problem, icon=":material/error:")
            else:
                st.rerun()
        with st.expander("How do I get a token?", icon=":material/key:"):
            st.caption("An administrator issues tokens. Each one is shown once.")
            st.code(TOKEN_COMMAND, language="bash", wrap_lines=True)
            st.caption("Reviewers can approve and reject actions. Requesters can start and view runs.")
