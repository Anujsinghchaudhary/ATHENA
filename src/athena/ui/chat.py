"""ChatGPT-style building blocks: the run history sidebar, conversation turns and the settings dialog.

Rule (unchanged): user, model and tool text is rendered with ``st.text``, ``st.code`` or ``st.json``. Widget labels
that must show such text (sidebar history) pass through ``fmt.safe_label`` first.
"""

from __future__ import annotations

import json
from typing import Any

import streamlit as st

from athena.preferences import UserPreferences
from athena.ui import format as fmt
from athena.ui import session
from athena.ui.client import ApiError
from athena.ui.components import ASSETS, timezone, when

HOME_PAGE = "views/home.py"
RUN_PAGE = "views/run.py"
AGENT_AVATAR = str(ASSETS / "mark.svg")
USER_AVATAR = "user"
REVIEWER_AVATAR = ":material/gavel:"


def open_run(run_id: str) -> None:
    st.switch_page(RUN_PAGE, query_params={"id": run_id})


def new_chat() -> None:
    st.switch_page(HOME_PAGE)


# Sidebar ------------------------------------------------------------------------------------------------
def sidebar(runs: list[dict[str, Any]], current_id: str | None) -> None:
    prefs = session.prefs()
    with st.sidebar:
        if st.button("New run", key="sidebar-new", icon=":material/edit_square:", type="tertiary", width="stretch"):
            new_chat()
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


def _account_menu() -> None:
    user = session.user()
    role = "Reviewer" if session.can_review() else "Requester"
    with st.popover(fmt.safe_label(user["username"], 24), icon=":material/account_circle:", width="stretch",
                    key="account-menu"):
        st.caption(f"Signed in as · {role}")
        st.text(user["username"])
        if st.button("Settings", key="open-settings", icon=":material/settings:", type="tertiary", width="stretch"):
            settings_dialog("Preferences")
        if st.button("API connections", key="open-connections", icon=":material/key:", type="tertiary",
                     width="stretch"):
            settings_dialog("API connections")
        # The console signs automatic sessions straight back in, so signing out would do nothing.
        if not session.is_automatic() and st.button("Sign out", key="sign-out", icon=":material/logout:",
                                                    type="tertiary", width="stretch"):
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
        user = session.user()
        st.caption("Signed in as")
        st.text(user["username"])
        st.caption("Role")
        if session.can_review():
            st.badge("Reviewer", icon=":material/verified_user:", color="green")
            st.caption("Can start runs and approve or reject proposed actions.")
        else:
            st.badge("Requester", icon=":material/person:", color="blue")
            st.caption("Can start and view runs. Decisions need a reviewer.")
        if session.is_automatic():
            st.caption("The console signs you in on its own. Anyone who can open this console uses this account.")
        else:
            st.caption("Your token is kept only in this browser session on the server. "
                       "Reloading the page signs you out.")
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
def user_message(text: str, caption: str | None = None) -> None:
    with st.chat_message("user", avatar=USER_AVATAR):
        st.text(text)
        if caption:
            st.caption(caption)


def assistant_turn(turn: dict[str, Any], prefs: UserPreferences, *, working: bool, position: int = 0) -> None:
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
        report = _last_report(events)
        if report:
            st.text(report)
        escalation = turn.get("escalation")
        if escalation:
            st.text(escalation.get("reason", ""))
            for number, call in enumerate(escalation.get("tool_calls", [])):
                action_card(call, key=f"action-{position}-{number}")


def _last_report(events: list[dict[str, Any]]) -> str | None:
    """The last plain reply (no tool call) from a specialist in this turn: its report to the supervisor."""
    for event in reversed(events):
        data = event.get("data") or {}
        if event.get("event") == "llm_call" and not data.get("tool_calls") and data.get("text"):
            return data["text"]
    return None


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


def decision_message(turn: dict[str, Any], prefs: UserPreferences) -> None:
    data = turn["data"]
    approved = data.get("decision") == "approve"
    reviewer = turn.get("actor", "").removeprefix("reviewer:")
    with st.chat_message("user", avatar=REVIEWER_AVATAR):
        with st.container(horizontal=True, vertical_alignment="center", gap="small"):
            st.badge("Approved" if approved else "Rejected", color="green" if approved else "violet",
                     icon=":material/check:" if approved else ":material/close:")
            st.caption(when(turn.get("ts"), prefs), width="content")
        st.text(f"{reviewer}: {data['comment']}" if data.get("comment") else reviewer)


def final_message(detail: dict[str, Any]) -> None:
    with st.chat_message("assistant", avatar=AGENT_AVATAR):
        if detail["status"] == "completed":
            st.text(detail["final_answer"] or "Done.")
        elif detail["status"] == "rejected":
            st.badge("Stopped", icon=":material/block:", color="violet")
            st.text(detail["final_answer"] or "The run was stopped by a reviewer.")
        elif detail["status"] == "failed":
            st.badge("Failed", icon=":material/error:", color="red")
            st.code(detail.get("error") or "The run failed.", language=None, wrap_lines=True)
