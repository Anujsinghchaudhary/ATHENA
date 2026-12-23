"""New run, ChatGPT style: a greeting, the composer, and suggestions."""

import uuid

import streamlit as st

from athena.samples import SAMPLE_TASK
from athena.ui import chat, session
from athena.ui import format as fmt
from athena.ui.client import ApiError

prefs = session.prefs()
session.show_flash()

try:
    with session.api() as api:
        config = api.config()
        runs = api.runs(limit=500)
except ApiError as exc:
    session.handle_api_error(exc)
    st.stop()

chat.sidebar(runs, current_id=None)

if "composer_key" not in st.session_state:
    st.session_state["composer_key"] = uuid.uuid4().hex  # Idempotency-Key: a double submit starts one run


def start(task: str) -> None:
    task = task.strip()
    if not task:
        return
    provider = st.session_state.get("composer_provider") or prefs.default_provider
    try:
        with session.api() as client:
            run = client.create_run(
                task,
                provider=None if provider == "server" else provider,
                max_steps=int(st.session_state.get("composer_steps") or config["max_steps"]),
                idempotency_key=st.session_state["composer_key"],
            )
    except ApiError as exc:
        session.handle_api_error(exc)
        return
    st.session_state.pop("composer_key", None)
    chat.open_run(run["id"])


with st.container(key="home-hero"):
    st.space("xxlarge")
    st.markdown("## What should ATHENA look into?", text_alignment="center")
    st.caption("The agents research and propose actions. Nothing changes until a reviewer approves.",
               text_alignment="center")
    st.space("small")

    waiting = [r for r in runs if r["status"] == "awaiting_approval"]
    if waiting and session.can_review():
        with st.container(horizontal=True, horizontal_alignment="center"):
            if st.button(f"{len(waiting)} run{'s' if len(waiting) != 1 else ''} waiting for your review",
                         key="home-review", icon=":material/pending_actions:"):
                chat.open_run(min(waiting, key=lambda r: r["updated_at"])["id"])

    prompt = st.chat_input("Describe an incident or a task", key="composer", max_chars=config["max_task_chars"])

    with st.container(horizontal=True, horizontal_alignment="center", vertical_alignment="center"):
        st.segmented_control(
            "Provider", ["server", "openai", "anthropic"],
            format_func=lambda v: f"Default ({fmt.PROVIDERS[config['default_provider']]})" if v == "server"
            else fmt.PROVIDERS[v],
            default=prefs.default_provider, key="composer_provider", required=True, label_visibility="collapsed",
        )
        with st.popover("Step budget", icon=":material/tune:", key="composer-options"):
            st.slider("LLM calls before asking a reviewer to continue", 2, config["max_steps"], config["max_steps"],
                      key="composer_steps")
        if config["llm_mode"] == "replay":
            st.badge("Replay mode", icon=":material/replay:", color="violet",
                     help="Model responses come from recordings, so only the recorded task gets answers.")

    st.space("small")
    st.caption("Try", text_alignment="center")
    with st.container(horizontal=True, horizontal_alignment="center"):
        if st.button("EU checkout payment timeouts", key="suggest-sample", icon=":material/shopping_cart:"):
            start(SAMPLE_TASK)
        if config["llm_mode"] != "replay":
            if st.button("Search index is lagging", key="suggest-search", icon=":material/search:"):
                start("New products have not appeared in search for 30 minutes. Find the runbook guidance and open "
                      "a ticket for the search team if the policy calls for one.")

if prompt:
    start(prompt if isinstance(prompt, str) else prompt.text)
