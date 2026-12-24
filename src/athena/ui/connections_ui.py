"""The "API connections" tab of the Settings dialog: connected providers, and adding one with Verify.

Everyone can add their own keys, which only they can see and use. Admins also see the connections shared with
everyone (free models under the daily limits), can share a new one, and can use the custom-URL presets.

Runs inside the Settings dialog, which Streamlit reruns on its own as widgets change; ``st.rerun(scope="fragment")``
refreshes the dialog without closing it. Names, URLs and messages that came from a user or a provider are shown
with ``st.text``; button labels use ``fmt.safe_label``.
"""

from __future__ import annotations

import hashlib
from typing import Any

import streamlit as st

from athena.ui import format as fmt
from athena.ui import session
from athena.ui.client import ApiError
from athena.ui.components import when

_TEST = "conn_test"  # last Verify result for the form: {"fingerprint": ..., "result": {...}}
_SAVE_ERROR = "conn_save_error"  # why the last Save failed, shown once under the Save button
_PRESET = "conn_preset"
_SHARED = "conn_shared"
_FORM_KEYS = ("conn_name", "conn_url", "conn_key", _SHARED, _TEST, _SAVE_ERROR)
_NOTICE = "conn_notice"  # success message shown at the top of the tab after a fragment rerun


def _fingerprint(preset: str, url: str, key: str) -> str:
    return hashlib.sha256(f"{preset}\n{url}\n{key}".encode()).hexdigest()


def _status_badge(status: str) -> None:
    label, icon, color = fmt.status_dot(status)
    st.badge(label, icon=icon, color=color)  # type: ignore[arg-type]


def _reset_form() -> None:
    for key in (*_FORM_KEYS, _PRESET):
        st.session_state.pop(key, None)


def render() -> None:
    admin = session.is_admin()
    try:
        with session.api() as api:
            presets = {p["key"]: p for p in api.providers()}
            connections = api.connections()
            models = api.models()
    except ApiError as exc:
        st.text(f"Could not load API connections (HTTP {exc.status}).")
        return

    notice = st.session_state.pop(_NOTICE, None)
    if notice:
        with st.container(horizontal=True, vertical_alignment="center", key="conn-notice"):
            st.badge("Done", icon=":material/check_circle:", color="green")
            st.text(notice, width="stretch")
    _built_in(models)
    if admin:
        shared = [c for c in connections if c["shared"]]
        st.markdown("**Shared with everyone**")
        if not shared:
            st.caption("None. Share a free-tier key so visitors can run on it within their daily limits.")
        for connection in shared:
            _connection_card(connection, presets.get(connection["preset"], {}))
    own = [c for c in connections if not c["shared"]]
    st.markdown("**Your API keys**")
    if not own:
        st.caption("None yet. Add a provider below, verify the key, and its models appear in New run. Only you can "
                   "see and use your keys, and runs on them are not limited.")
    for connection in own:
        _connection_card(connection, presets.get(connection["preset"], {}))

    st.divider(gap="small")
    _add_provider({k: p for k, p in presets.items() if admin or not p.get("admin_only")}, admin)


def _built_in(models: dict[str, Any]) -> None:
    server = [m for m in models["models"] if m["source"] == "server"]
    with st.container(border=True, gap="small"):
        with st.container(horizontal=True, vertical_alignment="center"):
            st.markdown("**Built in**", width="content")
            mode = fmt.LLM_MODES.get(models["llm_mode"])
            if mode:
                st.badge(mode.label, icon=mode.icon, color=mode.color)  # type: ignore[arg-type]
        for option in server:
            with st.container(horizontal=True, vertical_alignment="center"):
                st.text(f"{option['provider_label']} · {option['model']}", width="stretch")
                _status_badge("connected" if option["available"] else "failed")
        st.caption("Set by the server's environment (OPENAI_API_KEY, ANTHROPIC_API_KEY). In replay mode they answer "
                   "from recordings.")


def _connection_card(connection: dict[str, Any], preset: dict[str, Any]) -> None:
    """Every connection listed here is the caller's own, or a shared one shown only to admins: both manageable."""
    cid = connection["id"]
    with st.container(border=True, gap="small", key=f"conn-{cid}"):
        with st.container(horizontal=True, vertical_alignment="center"):
            st.markdown(f"**{preset.get('icon', ':material/link:')}**", width="content")
            st.text(connection["name"], width="content")
            st.caption(connection["label"], width="content")
            st.space("stretch")
            _status_badge(connection["status"])
        st.text(connection["status_detail"])
        details = [connection["base_url"]]
        if connection["api_key_hint"]:
            details.append(f"key {connection['api_key_hint']}")
        if connection["verified_at"]:
            details.append(f"verified {when(connection['verified_at'], session.prefs())}")
        st.text(" · ".join(details))
        if not connection["runnable"] and preset.get("note"):
            st.info(preset["note"], icon=":material/info:")
        if connection["models"]:
            with st.expander(f"{len(connection['models'])} {'agents' if not connection['runnable'] else 'models'}"):
                st.text("\n".join(connection["models"]))
        problem = st.session_state.pop(f"conn-problem-{cid}", None)
        if problem:
            st.error(problem, icon=":material/error:")
        with st.container(horizontal=True, gap="small"):
            if st.button("Verify", key=f"verify-{cid}", icon=":material/verified:"):
                _verify_saved(cid)
            if st.button("Remove", key=f"remove-{cid}", icon=":material/delete:", type="tertiary"):
                _remove(cid, connection["name"])


def _verify_saved(cid: str) -> None:
    try:
        with session.api() as api:
            outcome = api.verify_connection(cid)
    except ApiError as exc:
        st.session_state[f"conn-problem-{cid}"] = f"Verify failed (HTTP {exc.status})."
    else:
        result = outcome["result"]
        if result["ok"]:
            st.session_state[_NOTICE] = f"{result['message']}. The connection works."
        else:
            st.session_state[f"conn-problem-{cid}"] = result["message"]
    st.rerun(scope="fragment")


def _remove(cid: str, name: str) -> None:
    try:
        with session.api() as api:
            api.delete_connection(cid)
    except ApiError as exc:
        st.session_state[f"conn-problem-{cid}"] = (
            "Runs that are still active use this connection." if exc.status == 409
            else f"Remove failed (HTTP {exc.status})."
        )
    else:
        st.session_state[_NOTICE] = f"Removed {name}."
    st.rerun(scope="fragment")


def _add_provider(presets: dict[str, dict[str, Any]], admin: bool) -> None:
    st.markdown("**Add a provider**")
    with st.container(horizontal=True, gap="small", key="provider-tiles"):
        for key, preset in presets.items():
            selected = st.session_state.get(_PRESET) == key
            if st.button(preset["label"], key=f"tile-{key}", icon=preset["icon"],
                         type="primary" if selected else "secondary"):
                if not selected:
                    for form_key in _FORM_KEYS:
                        st.session_state.pop(form_key, None)
                    st.session_state[_PRESET] = key
                    st.rerun(scope="fragment")
    key = st.session_state.get(_PRESET)
    if key not in presets:
        st.caption("Choose a provider to connect.")
        return
    _connection_form(presets[key], admin)


def _connection_form(preset: dict[str, Any], admin: bool) -> None:
    key = preset["key"]
    with st.container(border=True, gap="small", key="connection-form"):
        with st.container(horizontal=True, vertical_alignment="center"):
            st.markdown(f"**{preset['icon']} {preset['label']}**", width="content")
            st.caption(preset["description"], width="stretch")
            if preset.get("key_url"):
                label = "Get an API key" if preset["key_required"] else "Setup guide"
                st.link_button(label, preset["key_url"], icon=":material/open_in_new:", type="tertiary")
        if preset.get("note"):
            st.info(preset["note"], icon=":material/info:")
        if _fields_form(preset):
            _verify_form(key, *_form_values(preset))
        url, api_key = _form_values(preset)
        test = st.session_state.get(_TEST)
        current = bool(test and test["fingerprint"] == _fingerprint(key, url, api_key))
        verified = current and test["result"]["ok"]
        if current:
            _verify_result(test["result"])
        if admin:
            st.toggle("Share with everyone as a free model", key=_SHARED,
                      help="Everyone can run on it within their daily limits. They never see the key.")
        with st.container(horizontal=True, gap="small", vertical_alignment="center"):
            if st.button("Save connection", key="conn-save", type="primary", icon=":material/add_link:",
                         disabled=not verified, help=None if verified else "Verify the connection first."):
                _save(preset, url, api_key)
            if st.button("Cancel", key="conn-cancel", type="tertiary"):
                _reset_form()
                st.rerun(scope="fragment")
        save_error = st.session_state.pop(_SAVE_ERROR, None)
        if save_error:
            st.error(save_error, icon=":material/error:")


def _fields_form(preset: dict[str, Any]) -> bool:
    """Name, Base URL and API key in one ``st.form``, so Verify submits all three values together.

    Separate text inputs commit on blur, one rerun each; a click on Verify that lands while one of those reruns is
    still in flight can reach the server before the key does. A form sends every field with the submit.
    """
    st.session_state.setdefault("conn_name", preset["label"])
    if preset["base_url_editable"]:
        st.session_state.setdefault("conn_url", preset["base_url"])
    with st.form("conn-fields", border=False, enter_to_submit=True):
        st.text_input("Name", key="conn_name", max_chars=60, help="How this connection appears in the model list.")
        if preset["base_url_editable"]:
            st.text_input("Base URL", key="conn_url", placeholder="https://.../v1",
                          help="Use host.docker.internal to reach a server on this machine.")
        else:
            st.caption(f"Endpoint: {preset['base_url']}")
        st.text_input(
            "API key" if preset["key_required"] else "API key (optional)",
            key="conn_key", type="password", placeholder=preset["key_placeholder"],
        )
        return st.form_submit_button("Verify", key="conn-verify", icon=":material/network_check:")


def _form_values(preset: dict[str, Any]) -> tuple[str, str]:
    url = (st.session_state.get("conn_url") or "") if preset["base_url_editable"] else ""
    return url, st.session_state.get("conn_key") or ""


def _verify_form(preset_key: str, url: str, api_key: str) -> None:
    try:
        with session.api() as api:
            result = api.test_connection(preset_key, url, api_key)
    except ApiError as exc:
        result = {"ok": False, "message": f"Verify failed (HTTP {exc.status}).", "models": []}
    st.session_state[_TEST] = {"fingerprint": _fingerprint(preset_key, url, api_key), "result": result}
    st.rerun(scope="fragment")


def _verify_result(result: dict[str, Any]) -> None:
    if not result["ok"]:
        with st.container(horizontal=True, vertical_alignment="center", key="conn-failed"):
            st.badge("Not connected", icon=":material/error:", color="red")
            st.text(result["message"], width="stretch")
        return
    with st.container(horizontal=True, vertical_alignment="center", key="conn-verified"):
        st.badge("Connected", icon=":material/check_circle:", color="green")
        st.text(result["message"], width="stretch")
    if result["models"]:
        more = f" and {len(result['models']) - 8} more" if len(result["models"]) > 8 else ""
        st.text(f"Models: {', '.join(result['models'][:8])}{more}")


def _save(preset: dict[str, Any], url: str, api_key: str) -> None:
    name = (st.session_state.get("conn_name") or preset["label"]).strip()
    try:
        with session.api() as api:
            connection = api.create_connection(preset["key"], name, url, api_key,
                                               shared=bool(st.session_state.get(_SHARED)))
    except ApiError as exc:
        # 409: the name is taken. 422: the provider refused the key on the final check. Both details are ATHENA's own.
        detail = exc.detail.rstrip(".")
        st.session_state[_SAVE_ERROR] = (
            f"{detail[:1].upper()}{detail[1:]}." if exc.status in (409, 422) else f"Save failed (HTTP {exc.status})."
        )
        st.rerun(scope="fragment")
    _reset_form()
    st.session_state[_NOTICE] = f"{connection['name']} connected. Its models are now in the New run model list."
    st.rerun(scope="fragment")
