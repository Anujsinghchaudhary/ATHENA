"""ChatGPT-style building blocks: the run history sidebar, conversation turns and the settings dialog.

Rule (unchanged): user, model and tool text is rendered with ``st.text``, ``st.code`` or ``st.json``. Widget labels
that must show such text (sidebar history) pass through ``fmt.safe_label`` first. Model replies go through
``model_text``: fenced code blocks become ``st.code`` cards, the prose around them stays ``st.text``. Attached images
render with ``st.image`` from the API's normalized bytes; their file names are sanitized and shown with ``st.text``.
The one place
model output runs as HTML is the live preview panel (``preview_panel``), inside a sandboxed frame with an opaque
origin and no network access (see ``preview``).
"""

from __future__ import annotations

import json
from typing import Any

import streamlit as st

from athena.images import safe_filename
from athena.preferences import UserPreferences
from athena.ui import format as fmt
from athena.ui import session, sign_in
from athena.ui.client import ApiError
from athena.ui.components import ASSETS, timezone, when

HOME_PAGE = "views/home.py"
RUN_PAGE = "views/run.py"
LIBRARY_PAGE = "views/library.py"
AGENT_AVATAR = str(ASSETS / "mark.svg")
USER_AVATAR = "user"
REVIEWER_AVATAR = ":material/gavel:"
HISTORY_SCOPES = ("Mine", "Everyone")


def open_run(run_id: str) -> None:
    st.switch_page(RUN_PAGE, query_params={"id": run_id})


def new_chat() -> None:
    st.switch_page(HOME_PAGE)


def open_library(tab: str = "Skills") -> None:
    """The Skills & Agents page, on its ``tab`` ("Skills" or "Agents")."""
    st.session_state["library_tab"] = tab
    st.session_state.pop("library_tabs", None)  # the tab bar's own state would win over the requested tab
    st.switch_page(LIBRARY_PAGE)


# Sidebar ------------------------------------------------------------------------------------------------
def history_mine() -> bool:
    """Whether the pages fetch only the caller's runs. Admins choose in the sidebar; everyone else sees their own."""
    return not session.is_admin() or st.session_state.get("history_scope", HISTORY_SCOPES[0]) == HISTORY_SCOPES[0]


def sidebar(runs: list[dict[str, Any]], current_id: str | None) -> None:
    """``runs``: fetched by the page with ``mine=history_mine()``."""
    prefs = session.prefs()
    with st.sidebar:
        if st.button("New run", key="sidebar-new", icon=":material/edit_square:", type="tertiary", width="stretch"):
            new_chat()
        if st.button("Skills & Agents", key="sidebar-library", icon=":material/extension:", type="tertiary",
                     width="stretch"):
            open_library()
        if session.is_admin():
            st.segmented_control("History", HISTORY_SCOPES, default=HISTORY_SCOPES[0], key="history_scope",
                                 required=True, label_visibility="collapsed", width="stretch",
                                 help="Admins can see everyone's runs.")
        query = st.text_input("Search runs", key="history_search", placeholder="Search runs",
                              icon=":material/search:", label_visibility="collapsed", persist_state="session")
        waiting = [r for r in runs if r["status"] == "awaiting_approval"]
        if waiting and not query:
            with st.container(key="sidebar-review"):  # keyed so CSS can style the caption as an amber label
                st.caption(f":material/pending_actions: Needs review · {len(waiting)}")
                for run in waiting[:5]:
                    _history_item(run, current_id, prefix="review")
        groups: dict[str, list[dict[str, Any]]] = {}
        for run in fmt.filter_runs(runs, "all", query or ""):
            groups.setdefault(fmt.history_group(run["created_at"], timezone()), []).append(run)
        if not runs:
            st.caption("No runs yet")
        elif query and not groups:
            st.caption("No runs match")
        shown = 0
        for group in fmt.HISTORY_GROUPS:
            items = groups.get(group, [])
            if not items or shown >= prefs.page_size * 3:
                continue
            st.caption(group)
            for run in items[: prefs.page_size * 3 - shown]:
                _history_item(run, current_id, prefix="hist")
                shown += 1
        st.space("stretch")
        _account_menu()


def _history_item(run: dict[str, Any], current_id: str | None, prefix: str) -> None:
    active = run["id"] == current_id
    # The status icon sits in the label so it can carry its semantic color; the label text is still the icon
    # plus fmt.safe_label(task), so status is never color alone.
    if st.button(
        fmt.history_label(run["task"], run["status"], 34),
        key=f"{prefix}-{run['id']}",
        type="secondary" if active else "tertiary",
        width="stretch",
    ):
        open_run(run["id"])


def role_label() -> str:
    """How the Account tab and the account menu describe the caller."""
    kind = session.kind()
    if session.is_admin():
        return "Admin"
    if kind == "guest":
        return "Guest"
    if kind == "google":
        return "Signed in with Google"
    return f"Access token · {str(session.user().get('role', '')).capitalize()}"


def _account_menu() -> None:
    guest = session.is_guest()
    with st.popover(fmt.safe_label(session.display_name(), 24), icon=":material/account_circle:", width="stretch",
                    key="account-menu"):
        st.caption(role_label())
        if not guest:
            st.text(session.display_name())
        if guest:
            sign_in.google_button("account-google-sign-in")
        if st.button("Settings", key="open-settings", icon=":material/settings:", type="tertiary", width="stretch"):
            settings_dialog("Preferences")
        if st.button("Your API keys", key="open-connections", icon=":material/key:", type="tertiary",
                     width="stretch"):
            settings_dialog("API connections")
        if guest:
            sign_in.token_form()
        elif st.button("Sign out", key="sign-out", icon=":material/logout:", type="tertiary", width="stretch"):
            session.sign_out("You are signed out.")
            st.rerun()


# Settings dialog -----------------------------------------------------------------------------------------
SETTINGS_TABS = ("API connections", "Preferences", "Account", "System")


# on_dismiss="rerun": closing the dialog refreshes the page, so new connections appear in the model list.
@st.dialog("Settings", width="large", on_dismiss="rerun")
def settings_dialog(tab: str = "API connections") -> None:
    import os

    from athena.ui import connections_ui

    prefs = session.prefs()
    connections_tab, general, account, system = st.tabs(list(SETTINGS_TABS), default=tab)
    with connections_tab:
        connections_ui.render()
    with general:
        st.markdown("**Display**")
        st.segmented_control("Auto-refresh", [0, 5, 15, 30], format_func=lambda s: "Off" if s == 0 else f"{s} s",
                             default=prefs.refresh_seconds, key="pref_refresh", required=True,
                             help="How often an active run updates on its own.")
        st.segmented_control("Times", ["relative", "absolute"],
                             format_func=lambda v: "Relative" if v == "relative" else "Absolute",
                             default=prefs.time_format, key="pref_time", required=True)
        st.segmented_control("History length", [10, 20, 50], format_func=lambda n: f"{n * 3} runs",
                             default=prefs.page_size, key="pref_page_size", required=True,
                             help="How many runs the sidebar lists.")
        st.caption("Theme follows your system. Switch it in the ⋮ menu at the top right.")
        st.markdown("**Runs and reviews**")
        st.segmented_control("Built-in model preselected for new runs", ["server", "openai", "anthropic"],
                             format_func=lambda v: "Server default" if v == "server" else fmt.PROVIDERS[v],
                             default=prefs.default_provider, key="pref_provider", required=True)
        st.toggle("Confirm before approving or rejecting", value=prefs.confirm_decisions, key="pref_confirm")
        st.divider(gap="small")
        with st.container(horizontal=True, horizontal_alignment="right"):
            if st.button("Restore defaults", key="restore-defaults", type="tertiary"):
                _save(UserPreferences(), "Preferences restored to the defaults.")
            if st.button("Save preferences", key="save-preferences", type="primary"):
                _save(
                    UserPreferences(
                        refresh_seconds=st.session_state["pref_refresh"],
                        page_size=st.session_state["pref_page_size"],
                        time_format=st.session_state["pref_time"],
                        default_provider=st.session_state["pref_provider"],
                        confirm_decisions=st.session_state["pref_confirm"],
                        default_view=prefs.default_view,
                    ),
                    "Preferences saved.",
                )
    with account:
        _account_tab()
    with system:
        try:
            with session.api() as api:
                config = api.config()
        except ApiError as exc:
            st.text(f"Could not load the server configuration (HTTP {exc.status}).")
        else:
            mode = fmt.LLM_MODES.get(config["llm_mode"], fmt.Meta(config["llm_mode"], ":material/help:"))
            with st.container(horizontal=True, vertical_alignment="center"):
                st.caption("Model calls", width="content")
                st.badge(mode.label, icon=mode.icon, color=mode.color)  # type: ignore[arg-type]
            for name in ("openai", "anthropic"):
                info = config["providers"][name]
                with st.container(horizontal=True, vertical_alignment="center"):
                    st.text(f"{fmt.PROVIDERS[name]} · {info['model']}", width="stretch")
                    if name == config["default_provider"]:
                        st.badge("Default", color="blue")
                    st.badge("Key set" if info["key_configured"] else "No key",
                             icon=":material/key:" if info["key_configured"] else ":material/key_off:",
                             color="green" if info["key_configured"] else "gray")
            st.text(f"{config['max_steps']} LLM calls per approval · tasks up to {config['max_task_chars']:,} "
                    f"characters · API {config['version']}")
            with st.container(horizontal=True):
                if traces := os.environ.get("ATHENA_TRACES_URL"):
                    st.link_button("Traces", traces, icon=":material/timeline:")
                if public_api := os.environ.get("ATHENA_PUBLIC_API_URL"):
                    st.link_button("API reference", f"{public_api.rstrip('/')}/docs", icon=":material/api:")


def _account_tab() -> None:
    kind = session.kind()
    st.caption("You are")
    st.text(session.display_name())
    if kind == "google" and session.user().get("display_name") != session.user()["username"]:
        st.caption("Account")
        st.text(session.user()["username"])
    st.caption("Access")
    if session.is_admin():
        st.badge(role_label(), icon=":material/verified_user:", color="green")
        st.caption("Sees everyone's runs, approves or rejects any run, and manages the models shared with everyone.")
    else:
        st.badge(role_label(), icon=":material/person:", color="blue")
        st.caption("Sees and decides only your own runs. Your API keys are private to you.")
    quota = session.quota()
    if quota:
        st.caption(f"Free runs on shared models today: {quota['used']} of {quota['limit']} used. Runs on your own "
                   "API key are not limited.")
    if kind == "guest":
        st.caption("As a guest, your history lasts as long as this browser tab. Reloading or closing it starts over.")
    elif kind == "google":
        st.caption("Your history is kept with your Google account, on any device.")
    else:
        st.caption("Your token is kept only in this browser session on the server. Reloading the page signs you out.")


def _save(preferences: UserPreferences, message: str) -> None:
    try:
        with session.api() as api:
            saved = api.save_preferences(preferences.model_dump())
    except ApiError as exc:
        st.error(f"Preferences were not saved (HTTP {exc.status}).", icon=":material/error:")
        return
    session.set_prefs(saved)
    for key in ("pref_refresh", "pref_page_size", "pref_time", "pref_provider", "pref_confirm"):
        st.session_state.pop(key, None)
    session.flash(message)
    st.rerun()


# Conversation --------------------------------------------------------------------------------------------
THUMBNAIL_WIDTH = 220


@st.cache_data(max_entries=128, ttl=3600, show_spinner=False)
def _attachment_bytes(username: str, run_id: str, attachment_id: str) -> bytes:
    """An attached image's bytes. ``username`` is part of the cache key, so one user's cache never serves another."""
    with session.api() as api:
        return api.attachment(run_id, attachment_id)


def attachment_thumbnails(run_id: str, items: list[dict[str, Any]], key: str) -> None:
    """Thumbnails of a message's images. Streamlit's fullscreen button on each shows it full size. File names are
    sanitized again and shown with ``st.text``, never as Markdown or HTML."""
    with st.container(horizontal=True, gap="small", key=key):
        for item in items:
            with st.container(width=THUMBNAIL_WIDTH, gap=None):
                try:
                    data = _attachment_bytes(str(session.user().get("username", "")), run_id, item["id"])
                except ApiError:
                    st.caption("Image unavailable")
                    continue
                # "stretch" inside the fixed-width column: Streamlit sends the whole image instead of a copy resized
                # to the thumbnail width, so the fullscreen view is sharp.
                st.image(data, width="stretch")
                st.text(safe_filename(item.get("filename") or ""), width="stretch")


def user_message(text: str, caption: str | None = None, *, run_id: str | None = None,
                 images: list[dict[str, Any]] | None = None, key: str = "user") -> None:
    """``images``: the message's attachments (GET /runs/{id} ``attachments``); ``key`` is unique per message."""
    with st.chat_message("user", avatar=USER_AVATAR):
        st.text(text)
        if images and run_id:
            attachment_thumbnails(run_id, images, key=f"thumbs-{key}")
        if caption:
            st.caption(caption)


def assistant_turn(turn: dict[str, Any], prefs: UserPreferences, *, working: bool, position: int = 0,
                   question: str | None = None) -> None:
    """``question``: for the review that is still open, the agent's plain question replaces the technical reason."""
    events = turn["events"]
    with st.chat_message("assistant", avatar=AGENT_AVATAR):
        if events:
            with st.status(fmt.steps_label(events, working), state="running" if working else "complete",
                           expanded=False):
                for event in events:
                    meta = fmt.describe_event(event)
                    with st.container(horizontal=True, vertical_alignment="center", gap="small"):
                        st.badge("", icon=meta.icon, color=meta.color)  # type: ignore[arg-type]
                        st.text(meta.label, width="stretch")
                        st.caption(when(event.get("ts"), prefs), width="content")
        report = fmt.last_report(events)
        if report:
            model_text(report, key=f"report-{position}")
        escalation = turn.get("escalation")
        if escalation:
            if not question:
                st.text(escalation.get("reason", ""))
            for number, call in enumerate(escalation.get("tool_calls", [])):
                action_card(call, key=f"action-{position}-{number}")
            if question:
                st.text(question)


def action_card(call: dict[str, Any], key: str | None = None) -> None:
    meta = fmt.tool_meta(call.get("name", ""))
    with st.container(border=True, gap="small", key=key):  # keyed so CSS can render it as an elevated card
        st.markdown(f"**{meta.icon} {meta.label}**")
        for name, value in (call.get("arguments") or {}).items():
            label, content = st.columns([1, 4])
            pretty = fmt.field_label(str(name))
            if pretty:
                label.caption(pretty)
            else:
                label.text(str(name))
            content.text(value if isinstance(value, str) else json.dumps(value, ensure_ascii=False))


def model_text(text: str, key: str) -> None:
    """A model reply: prose as ``st.text`` and each fenced code block as a code card. ``key`` is unique per reply."""
    for number, segment in enumerate(fmt.split_code_blocks(text)):
        if segment.kind == "code":
            code_card(segment.content, segment.language, key=f"code-{key}-{number}")
        else:
            st.text(segment.content)


def code_card(code: str, language: str, key: str) -> None:
    """A dark code card: a header with the language badge and name, then the highlighted code. The copy button is
    st.code's own, which copies the whole block; CSS moves it into the header. Badge and name come from the fixed
    ``fmt.code_language`` table (an unknown tag only when it is plain characters) and render as text anyway."""
    badge, label, highlight = fmt.code_language(language)
    with st.container(key=key, gap=None):  # keyed so CSS (st-key-code-...) can render the card
        with st.container(horizontal=True, vertical_alignment="center", gap="small", key=f"codebar-{key}"):
            if badge:
                with st.container(width="content", key=f"codebadge-{key}"):
                    st.text(badge, width="content")
            st.text(label, width="content")
        st.code(code, language=highlight)


def decision_message(turn: dict[str, Any], prefs: UserPreferences) -> None:
    data = turn["data"]
    approved = data.get("decision") == "approve"
    reviewer = turn.get("actor", "").removeprefix("reviewer:")
    if reviewer == session.user().get("username"):
        reviewer = "You"
    with st.chat_message("user", avatar=REVIEWER_AVATAR):
        with st.container(horizontal=True, vertical_alignment="center", gap="small"):
            st.badge("Approved" if approved else "Rejected", color="green" if approved else "violet",
                     icon=":material/check:" if approved else ":material/close:")
            st.caption(when(turn.get("ts"), prefs), width="content")
        st.text(f"{reviewer}: {data['comment']}" if data.get("comment") else reviewer)


def answer_message(text: str, key: str = "answer") -> None:
    """An earlier final answer in a conversation that continued after it. ``key``: unique per answer on the page."""
    with st.chat_message("assistant", avatar=AGENT_AVATAR):
        model_text(text, key=key)


def final_message(detail: dict[str, Any]) -> None:
    with st.chat_message("assistant", avatar=AGENT_AVATAR):
        if detail["status"] == "completed":
            model_text(detail["final_answer"] or "Done.", key="final")
        elif detail["status"] == "rejected":
            st.badge("Stopped", icon=":material/block:", color="violet")
            model_text(detail["final_answer"] or "The run was stopped by a reviewer.", key="final")
        elif detail["status"] == "failed":
            st.badge("Failed", icon=":material/error:", color="red")
            st.code(detail.get("error") or "The run failed.", language=None, wrap_lines=True)
