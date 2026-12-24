"""One run as a conversation: the task, the agents' turns, review requests and decisions, the final answer."""

import json

import streamlit as st

from athena.ui import chat, mindmap_ui, session
from athena.ui import format as fmt
from athena.ui.client import ApiError
from athena.ui.components import when

prefs = session.prefs()
session.show_flash()
run_id = st.query_params.get("id", "")

try:
    with session.api() as api:
        runs = api.runs(limit=500, mine=chat.history_mine())
        detail = api.run(run_id) if run_id else None
except ApiError as exc:
    session.handle_api_error(exc)
    st.stop()

chat.sidebar(runs, current_id=run_id or None)
if detail is None:
    chat.new_chat()

status = detail["status"]
requester = "You" if detail["created_by"] == session.user()["username"] else detail["created_by"]
escalation = detail.get("pending_escalation") if status == "awaiting_approval" else None


def toggle_map() -> None:
    st.session_state["agent_map_open"] = not st.session_state.get("agent_map_open", False)


# Header: title, status, details -------------------------------------------------------------------------
with st.container(horizontal=True, vertical_alignment="center", key="run-header"):
    st.markdown(f"**{fmt.status_meta(status).icon} Run {fmt.short_id(detail['id'])}**", width="content")
    meta = fmt.status_meta(status)
    st.badge(meta.label, icon=meta.icon, color=meta.color)  # type: ignore[arg-type]
    if status in fmt.ACTIVE:
        # An activity indicator: CSS draws a pulsing dot before the caption. Streamlit drops empty containers, so
        # it carries a word, which also keeps the signal from being color or motion alone.
        with st.container(key="run-pulse", horizontal=True, vertical_alignment="center", width="content"):
            st.caption(fmt.ACTIVE_MARKER)
    st.space("stretch")
    with st.popover("Details", icon=":material/info:", key="run-details"):
        st.caption("Provider")
        st.text(f"{fmt.provider_label(detail['provider'])} · {detail['model']}")
        st.caption("Progress")
        st.progress(min(detail["step_count"] / max(detail["max_steps"], 1), 1.0),
                    text=f"{detail['step_count']} of {detail['max_steps']} LLM steps per approval")
        st.caption("Requested by")
        st.text(requester)
        st.caption("Tool calls")
        if detail["tool_executions"]:
            st.dataframe(
                [{"Tool": fmt.tool_meta(t["tool_name"]).label, "Arguments": json.dumps(t["arguments"]),
                  "Runs": t["executions"], "Reused": t["replays"]} for t in detail["tool_executions"]],
                hide_index=True,
            )
        else:
            st.text("None yet")
        with st.expander("Raw audit events", icon=":material/data_object:"):
            st.json(detail["events"], expanded=False)
    st.button("Refresh", key="refresh", icon=":material/refresh:", type="tertiary")
    map_open = st.session_state.get("agent_map_open", False)
    st.button("Hide agent map" if map_open else "Agent map", key="agent-map", icon=":material/account_tree:",
              type="tertiary", on_click=toggle_map)

# Agent map: a live mind map of who is working now, on what, and the estimated finish ---------------------
if st.session_state.get("agent_map_open", False):
    mindmap_ui.panel(run_id, detail)

# Conversation --------------------------------------------------------------------------------------------
chat.user_message(detail["task"], caption=f"{requester} · {when(detail['created_at'], prefs)}")
turns = fmt.conversation(detail["events"])
finished = status in ("completed", "rejected", "failed")
for index, turn in enumerate(turns):
    if turn["role"] == "user":
        if turn.get("kind") == "reply":
            chat.user_message(turn["data"].get("message", ""), caption=f"{requester} · {when(turn.get('ts'), prefs)}")
        else:
            chat.decision_message(turn, prefs)
        continue
    last = index == len(turns) - 1
    if turn["events"] or turn.get("escalation") or (last and status in fmt.ACTIVE):
        chat.assistant_turn(turn, prefs, working=last and status in fmt.ACTIVE, position=index)
    if turn.get("answer") and not (last and finished):  # the last answer comes from the run itself, below
        chat.answer_message(turn["answer"])
if finished:
    chat.final_message(detail)


# Review --------------------------------------------------------------------------------------------------
def submit(decision: str) -> None:
    comment = st.session_state.get("comment", "")
    try:
        with session.api() as client:
            client.decide(run_id, escalation["id"], decision, comment)
    except ApiError as exc:
        detail = exc.detail.rstrip(".")
        st.session_state["decision_problem"] = (
            "This review was already decided, or the run moved on." if exc.status == 409
            else f"{detail[:1].upper()}{detail[1:]}." if exc.status == 403
            else f"The decision was not recorded (HTTP {exc.status})."
        )
        return
    st.session_state.pop("comment", None)
    session.flash("Approved. The run continues." if decision == "approve" else "Rejected. The run stops.",
                  ":material/check_circle:" if decision == "approve" else ":material/block:")


@st.dialog("Confirm your decision")
def confirm(decision: str) -> None:
    calls = escalation.get("tool_calls", [])
    if decision == "approve" and calls:
        st.markdown(f"**Approve and run {len(calls)} action{'s' if len(calls) != 1 else ''}:**")
        for call in calls:
            meta = fmt.tool_meta(call["name"])
            st.markdown(f"{meta.icon} {meta.label}")
    elif decision == "approve":
        st.markdown("**Approve.** The run continues.")
    else:
        st.markdown("**Reject and stop the run.** Nothing proposed will run.")
    with st.container(horizontal=True, horizontal_alignment="right"):
        if st.button("Cancel", key="confirm-cancel"):
            st.rerun()
        if st.button("Approve" if decision == "approve" else "Reject", key="confirm-decision", type="primary"):
            submit(decision)
            st.rerun()


if escalation:
    problem = st.session_state.pop("decision_problem", None)
    if problem:
        st.error(problem, icon=":material/error:")
    with st.container(border=True, key="review-bar"):
        with st.container(horizontal=True, vertical_alignment="center"):
            st.markdown("**:material/gavel: Review required**", width="content")
            st.caption(f"{fmt.ESCALATIONS.get(escalation['kind'], 'Review')} · waiting "
                       f"{fmt.age(escalation.get('created_at'))}", width="content")
        context = escalation.get("context") or {}
        with st.expander("What the agent saw", icon=":material/visibility:"):
            if context.get("instructions"):
                st.caption("Instructions from the supervisor")
                st.text(context["instructions"])
            for item in context.get("untrusted_context") or []:
                st.caption("Report or tool result (untrusted data)")
                st.code(item, language="json", wrap_lines=True)
        if session.can_decide(detail):
            st.text_area("Comment", key="comment", max_chars=2000, height=68, label_visibility="collapsed",
                         placeholder="Add a comment for the audit log (optional)")
            with st.container(horizontal=True, gap="small"):
                if prefs.confirm_decisions:
                    if st.button("Approve", key="approve", type="primary", icon=":material/check:"):
                        confirm("approve")
                    if st.button("Reject", key="reject", icon=":material/close:"):
                        confirm("reject")
                else:
                    st.button("Approve", key="approve", type="primary", icon=":material/check:",
                              on_click=submit, args=("approve",))
                    st.button("Reject", key="reject", icon=":material/close:", on_click=submit, args=("reject",))
        else:
            st.info("Only the person who started this run or an admin can approve or reject.", icon=":material/lock:")


# Reply: the conversation continues with the same model ---------------------------------------------------
def send_reply(text: str) -> None:
    try:
        with session.api() as client:
            client.reply(run_id, text)
    except ApiError as exc:
        if exc.status == 409:
            st.warning("ATHENA is still working on this run. Reply when it has finished.", icon=":material/schedule:")
        else:
            session.handle_api_error(exc)
        return
    session.refresh_user()  # a reply on a shared model uses one of today's free runs
    st.rerun()


if status in ("completed", "rejected") and detail["created_by"] == session.user()["username"]:
    reply_text = st.chat_input("Reply to ATHENA", key="reply", max_chars=4000)
    if reply_text:
        text = reply_text if isinstance(reply_text, str) else reply_text.text
        if text.strip():
            send_reply(text.strip())


# Live updates while the agents work ---------------------------------------------------------------------
def watch() -> None:
    try:
        with session.api() as client:
            latest = client.run(run_id)
    except ApiError:
        return
    if (latest["status"], len(latest["events"])) != (status, len(detail["events"])):
        st.rerun()


if status in fmt.ACTIVE and prefs.refresh_seconds:
    st.fragment(watch, run_every=prefs.refresh_seconds)()
