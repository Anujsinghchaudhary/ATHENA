"""ATHENA console (Streamlit), laid out like a chat app.

Left sidebar: New run, search, runs waiting for review, run history by day, and the account menu (settings,
sign out). Main area: a composer for new runs, or one run as a conversation.

Run: ``streamlit run src/athena/ui/app.py`` from the repository root (so ``.streamlit/config.toml`` applies).
Every action goes through the ATHENA API with the user's token; the console has no database access.
"""

import streamlit as st

from athena.ui import session, sign_in
from athena.ui.chat import HOME_PAGE, RUN_PAGE
from athena.ui.components import ASSETS

st.set_page_config(
    page_title="ATHENA",
    page_icon=str(ASSETS / "mark.svg"),
    layout="centered",
    initial_sidebar_state="expanded",
    menu_items={"About": "ATHENA: agents investigate and propose actions; people decide what runs."},
)
st.logo(str(ASSETS / "logo.svg"), icon_image=str(ASSETS / "mark.svg"), size="large")
# The design system goes through st.markdown with unsafe_allow_html (raw HTML, no JavaScript): in 1.69 the
# st.html path did not reliably get a style-only payload into the DOM, while this one is verified to. The file is
# a static asset shipped with the console - never pass user text here.
st.markdown(f"<style>{(ASSETS / 'chat.css').read_text(encoding='utf-8')}</style>", unsafe_allow_html=True)

pages = [
    st.Page(HOME_PAGE, title="New run", icon=":material/edit_square:", default=True),
    st.Page(RUN_PAGE, title="Run", icon=":material/forum:", url_path="run"),
]
page = st.navigation(pages, position="hidden")

if not session.signed_in():
    if session.automatic_sign_in_configured():
        problem = session.automatic_sign_in()
        if problem:
            sign_in.render_unavailable(problem)
            st.stop()
    else:
        sign_in.render()
        st.stop()
page.run()
