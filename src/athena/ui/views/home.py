"""New run, ChatGPT style: a greeting, the composer, and suggestions."""

import uuid

import streamlit as st

from athena.samples import SAMPLE_TASK
from athena.ui import chat, session, sign_in
from athena.ui import format as fmt
from athena.ui.client import ApiError

prefs = session.prefs()
session.show_flash()

try:
    with session.api() as api:
        config = api.config()
        runs = api.runs(limit=500, mine=chat.history_mine())
        catalog = api.models()
except ApiError as exc:
    session.handle_api_error(exc)
    st.stop()

chat.sidebar(runs, current_id=None)

# Model list: the server's providers first, then every model of every verified connection.
options = {m["ref"]: m for m in catalog["models"] if m["available"]}
preferred = config["default_provider"] if prefs.default_provider == "server" else prefs.default_provider
if st.session_state.get("composer_model") not in options:  # first visit, or the connection was removed
    st.session_state.pop("composer_model", None)
default_ref = preferred if preferred in options else next(iter(options), None)

if "composer_key" not in st.session_state:
    st.session_state["composer_key"] = uuid.uuid4().hex  # Idempotency-Key: a double submit starts one run


def start(task: str) -> None:
    task = task.strip()
    if not task:
        return
    model_ref = st.session_state.get("composer_model") or default_ref
    if model_ref is None:
        st.warning("No model is available. Add an API connection first.", icon=":material/key_off:")
        return
    try:
        with session.api() as client:
            run = client.create_run(
                task,
                model_ref=model_ref,
                max_steps=int(st.session_state.get("composer_steps") or config["max_steps"]),
                idempotency_key=st.session_state["composer_key"],
            )
    except ApiError as exc:
        session.handle_api_error(exc)
        return
    st.session_state.pop("composer_key", None)
    session.refresh_user()  # one of today's free runs may be used
    chat.open_run(run["id"])


with st.container(key="home-hero"):
    st.space("xxlarge")
    st.markdown("## What should ATHENA look into?", text_alignment="center")
    st.caption("The agents research and propose actions. Nothing changes until you approve.",
               text_alignment="center")
    st.space("small")
    notice = session.pop_notice()
    if notice:
        st.info(notice, icon=":material/info:")
    if session.is_guest():
        sign_in.guest_banner()

    waiting = [r for r in runs if r["status"] == "awaiting_approval" and session.can_decide(r)]
    if waiting:
        with st.container(horizontal=True, horizontal_alignment="center"):
            if st.button(f"{len(waiting)} run{'s' if len(waiting) != 1 else ''} waiting for your review",
                         key="home-review", icon=":material/pending_actions:"):
                chat.open_run(min(waiting, key=lambda r: r["updated_at"])["id"])

    prompt = st.chat_input("Describe an incident or a task", key="composer", max_chars=config["max_task_chars"])

    with st.container(horizontal=True, horizontal_alignment="center", vertical_alignment="center",
                      key="composer-bar"):
        refs_in_order = list(options)
        selected = st.selectbox(
            "Model", refs_in_order, index=refs_in_order.index(default_ref) if default_ref in options else None,
            format_func=lambda ref: fmt.model_label(options[ref]), key="composer_model",
            label_visibility="collapsed", width=380, placeholder="No models: add an API connection",
            help="Every model from the server and your verified API connections.",
        )
        with st.popover("Step budget", icon=":material/tune:", key="composer-options"):
            st.slider("LLM calls before asking a reviewer to continue", 2, config["max_steps"], config["max_steps"],
                      key="composer_steps")
        if st.button("Add API", key="home-add-api", icon=":material/add_link:", type="tertiary",
                     help="Connect OpenAI, Anthropic, Groq, OpenRouter, Ollama and more."):
            chat.settings_dialog("API connections")
        chosen = options.get(selected or "")
        if chosen and chosen["source"] == "server" and catalog["llm_mode"] == "replay":
            st.badge("Replay", icon=":material/replay:", color="violet",
                     help="Built-in models answer from recordings, so only the recorded task gets answers. "
                     "Models from your API connections always call the provider.")
        elif chosen and chosen["source"] == "connection":
            st.badge("Live", icon=":material/bolt:", color="green", help="Calls the provider with your API key.")

    quota = session.quota()
    if quota:
        st.caption(f"{quota['remaining']} of {quota['limit']} free runs left today. Runs on your own API key are "
                   "not limited.", text_alignment="center")

    st.space("small")
    st.caption("Try", text_alignment="center")
    with st.container(horizontal=True, horizontal_alignment="center", key="home-suggest"):
        if st.button("EU checkout payment timeouts", key="suggest-sample", icon=":material/shopping_cart:"):
            start(SAMPLE_TASK)
        if config["llm_mode"] != "replay":
            if st.button("Search index is lagging", key="suggest-search", icon=":material/search:"):
                start("New products have not appeared in search for 30 minutes. Find the runbook guidance and open "
                      "a ticket for the search team if the policy calls for one.")

if prompt:
    start(prompt if isinstance(prompt, str) else prompt.text)
