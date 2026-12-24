"""New run, ChatGPT style: a greeting, the composer, and suggestions."""

import uuid

import streamlit as st

from athena.samples import SAMPLE_TASK
from athena.ui import attachments, chat, logos, session, sign_in
from athena.ui import format as fmt
from athena.ui.client import ApiError

AUTO = "auto"  # model_ref the API resolves to the most efficient free model (athena.providers.capabilities)
NOT_AVAILABLE = "Not available"
PICKER_SEARCH_FROM = 8  # more models than this: show a search box (connections may list up to 300)
PICKER_MAX_ROWS = 50  # rows rendered at once; each is a widget built on every rerun

prefs = session.prefs()
session.show_flash()

try:
    with session.api() as api:
        config = api.config()
        runs = api.runs(limit=500, mine=chat.history_mine())
        catalog = api.models()
        agents = api.agents()
        skills = api.skills()
except ApiError as exc:
    session.handle_api_error(exc)
    st.stop()

chat.sidebar(runs, current_id=None)

# Model list: the server's providers first, then every model of every verified connection.
options = {m["ref"]: m for m in catalog["models"] if m["available"]}
auto_ref = (catalog.get("auto") or {}).get("ref")
preferred = config["default_provider"] if prefs.default_provider == "server" else prefs.default_provider
default_ref = preferred if preferred in options else next(iter(options), None)
stored = st.session_state.get("composer_model")
if not (stored in options or (stored == AUTO and auto_ref in options)):  # first visit, or the model went away
    st.session_state["composer_model"] = default_ref


def effective_option() -> dict | None:
    """The model a run would use: the selected one, or for Auto the free model the API picks."""
    ref = st.session_state.get("composer_model") or default_ref
    return options.get(auto_ref if ref == AUTO else ref)


def chosen_effort() -> str | None:
    """The reasoning effort to send, only when the effective model offers it."""
    efforts = (effective_option() or {}).get("reasoning_efforts") or []
    effort = st.session_state.get("composer_effort")
    return effort if effort in efforts else None


if "composer_key" not in st.session_state:
    st.session_state["composer_key"] = uuid.uuid4().hex  # Idempotency-Key: a double submit starts one run


def start(task: str, images: list[dict[str, str]] | None = None) -> None:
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
                reasoning_effort=chosen_effort(),
                agent_id=st.session_state.get("composer_agent"),
                skill_ids=fmt.run_skill_ids(selected_agent(), checked_skill_ids()),
                images=images,
            )
    except ApiError as exc:
        session.handle_api_error(exc)
        return
    st.session_state.pop("composer_key", None)
    session.refresh_user()  # one of today's free runs may be used
    chat.open_run(run["id"])


def choose_model(ref: str) -> None:
    st.session_state["composer_model"] = ref


def row_label(option: dict) -> str:
    """Picker row: the model, then a Free (green) or Paid (blue) pill. Labels render a Markdown subset; the name
    is cleaned by format.model_row_label and the badge text is fixed."""
    text, color = fmt.tier_badge(option)
    return f"{fmt.model_row_label(option)} :{color}-badge[{text}]"


def model_picker() -> None:
    """A popover list like a chat app's model menu: company logo (green free, blue paid), name and pill."""
    selected = st.session_state.get("composer_model")
    auto_option = options.get(auto_ref or "")
    current = auto_option if selected == AUTO else options.get(selected or "")
    if selected == AUTO:
        label = "Auto"
    elif current:
        label = fmt.model_row_label(current)
    else:
        label = "No models: add an API connection"
    with st.container(key=logos.picker_key(None if selected == AUTO else (current or {}))), \
            st.popover(label, key="composer-model-picker", width=380, disabled=not options,
                       help="Every model from the server and your verified API connections."):
        st.caption(":green-badge[Free] shared models (daily limit), local Ollama and OpenRouter ∶free · "
                   ":blue-badge[Paid] bills your own API key")
        auto_help = (f"Picks the most efficient free model: {fmt.model_row_label(auto_option)}." if auto_option
                     else "No free model is available right now.")
        auto_name = fmt.model_row_label(auto_option) if auto_option else "no free model"
        st.button(f"Auto · {auto_name} :green-badge[Free]", key=fmt.model_option_key(AUTO), width="stretch",
                  type="secondary" if selected == AUTO else "tertiary", disabled=auto_option is None,
                  help=auto_help, on_click=choose_model, args=(AUTO,))
        rows = fmt.picker_order(list(options.values()))
        query = ""
        if len(rows) > PICKER_SEARCH_FROM:
            query = st.text_input("Search models", key="composer_model_search", placeholder="Search models",
                                  label_visibility="collapsed", icon=":material/search:")
        shown, matches = fmt.filter_models(rows, query, limit=PICKER_MAX_ROWS)
        for option in shown:
            st.button(row_label(option), key=fmt.model_option_key(option), width="stretch",
                      type="secondary" if option["ref"] == selected else "tertiary",
                      on_click=choose_model, args=(option["ref"],))
        if matches > len(shown):
            st.caption(f"Showing {len(shown)} of {matches} models. Type to narrow the list.")
        elif not shown:
            st.caption("No model matches.")


def effort_select() -> None:
    """Reasoning effort for the effective model, or a disabled 'Not available' when it has none."""
    option = effective_option()
    efforts = list((option or {}).get("reasoning_efforts") or [])
    if not efforts:
        st.session_state["composer_effort"] = NOT_AVAILABLE
        st.selectbox("Reasoning effort", [NOT_AVAILABLE], key="composer_effort", disabled=True, width=170,
                     label_visibility="collapsed", help="This model does not support reasoning effort.")
        return
    st.session_state["composer_effort"] = fmt.effort_choice(option, st.session_state.get("composer_effort"))
    st.selectbox("Reasoning effort", efforts, key="composer_effort", format_func=fmt.effort_label, width=170,
                 label_visibility="collapsed",
                 help="Reasoning effort: higher thinks longer for harder problems, lower answers faster.")


# Agent dropdown: a saved custom agent and extra skills from ATHENA's memory (the Skills & Agents page).
agents_by_id = {a["id"]: a for a in agents}
if st.session_state.get("composer_agent") not in agents_by_id:  # none chosen yet, or it was deleted
    st.session_state["composer_agent"] = None
SKILL_HELP_CHARS = 120


def selected_agent() -> dict | None:
    return agents_by_id.get(st.session_state.get("composer_agent") or "")


def checked_skill_ids() -> list[str]:
    """The skills ticked in the Agent dropdown, in list order."""
    return [s["id"] for s in skills if st.session_state.get(fmt.skill_option_key(s["id"]))]


def choose_agent(agent_id: str | None) -> None:
    st.session_state["composer_agent"] = agent_id


def skill_rows(agent: dict | None) -> None:
    """One checkbox per installed skill. The chosen agent's own skills are shown ticked and greyed out."""
    included = set((agent or {}).get("skill_ids") or [])
    for skill in skills:
        label = fmt.safe_label(skill["name"], 40)
        tip = fmt.safe_label(skill.get("description", ""), SKILL_HELP_CHARS)
        if skill["id"] in included:
            # Its own key: forcing the free checkbox's state would leave it ticked after switching agents.
            st.checkbox(label, value=True, disabled=True, help=tip, key=f"{fmt.skill_option_key(skill['id'])}-agent")
            st.caption(f"Included by {fmt.safe_label(agent['name'], 40)}")  # type: ignore[index]
        else:
            st.checkbox(label, key=fmt.skill_option_key(skill["id"]), help=tip)


def agent_picker() -> None:
    """Beside reasoning effort: ATHENA or a saved agent, plus every installed skill to add to the run."""
    agent = selected_agent()
    count = len(agent.get("skill_ids") or []) if agent else 0
    count += len(fmt.run_skill_ids(agent, checked_skill_ids()))
    with st.popover(fmt.agent_picker_label(agent, count), key="composer-agent-picker", icon=":material/smart_toy:",
                    width=320, help="Pick a custom agent and the skills from ATHENA's memory for this run."):
        st.caption("Agents")
        st.button("ATHENA (default)", key=fmt.agent_option_key(None), width="stretch",
                  type="secondary" if agent is None else "tertiary", on_click=choose_agent, args=(None,))
        for option in agents:
            st.button(fmt.safe_label(option["name"], 40), key=fmt.agent_option_key(option["id"]), width="stretch",
                      type="secondary" if option is agent else "tertiary", on_click=choose_agent,
                      args=(option["id"],))
        if st.button("Build an agent", key="composer-build-agent", icon=":material/add:", type="tertiary",
                     width="stretch"):
            chat.open_library("Agents")
        st.caption("Skills")
        if not skills:
            st.caption("No skills installed yet.")
            if st.button("Install skills", key="composer-install-skills", icon=":material/download:",
                         type="tertiary", width="stretch"):
                chat.open_library("Skills")
        skill_rows(agent)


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

    image_max_bytes = int(config.get("image_max_bytes") or 5 * 1024 * 1024)
    vision = bool((effective_option() or {}).get("vision"))
    if vision:
        prompt = st.chat_input("Describe an incident or a task, or attach a screenshot", key="composer",
                               max_chars=config["max_task_chars"], accept_file="multiple",
                               file_type=attachments.FILE_TYPES,
                               max_upload_size=attachments.upload_size_mb(image_max_bytes))
    else:
        prompt = st.chat_input("Describe an incident or a task", key="composer", max_chars=config["max_task_chars"])

    with st.container(horizontal=True, horizontal_alignment="center", vertical_alignment="center",
                      key="composer-bar"):
        model_picker()
        effort_select()
        agent_picker()
        with st.popover("Step budget", icon=":material/tune:", key="composer-options"):
            st.slider("LLM calls before asking a reviewer to continue", 2, config["max_steps"], config["max_steps"],
                      key="composer_steps")
        if st.button("Add API", key="home-add-api", icon=":material/add_link:", type="tertiary",
                     help="Connect OpenAI, Anthropic, Groq, OpenRouter, Ollama and more."):
            chat.settings_dialog("API connections")
        chosen = effective_option()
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
    st.caption(attachments.PROVIDER_NOTICE if vision else attachments.NO_VISION_NOTICE, text_alignment="center")

    st.space("small")
    st.caption("Try", text_alignment="center")
    with st.container(horizontal=True, horizontal_alignment="center", key="home-suggest"):
        if st.button("EU checkout payment timeouts", key="suggest-sample", icon=":material/shopping_cart:"):
            start(SAMPLE_TASK)
        if config["llm_mode"] != "replay":
            if st.button("Search index is lagging", key="suggest-search", icon=":material/search:"):
                start("New products have not appeared in search for 30 minutes. Find the runbook guidance and open "
                      "a ticket for the search team if the policy calls for one.")

if prompt is not None:
    prompt_text, prompt_files = attachments.read_chat_value(prompt)
    submission = attachments.build_submission(prompt_text, prompt_files, vision=vision,
                                              max_images=int(config.get("image_max_per_message") or 4),
                                              max_bytes=image_max_bytes)
    if submission.error:
        st.warning(submission.error, icon=":material/image_not_supported:")
    elif submission.ready:
        start(submission.text, submission.images or None)
