"""One run as a conversation: the task, the agents' turns, review requests and decisions, the final answer."""

import json
from contextlib import AbstractContextManager, nullcontext
from typing import Any

import streamlit as st

from athena.ui import (
    attachments,
    chat,
    mindmap_ui,
    preview,
    preview_panel,
    review,
    session,
)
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
        if detail.get("agent") or detail.get("skills"):  # custom agent and skills chosen for this run
            st.caption("Agent")
            st.text((detail.get("agent") or {}).get("name") or fmt.DEFAULT_AGENT)
            if detail.get("skills"):
                st.caption("Skills")
                st.text(", ".join(detail["skills"]))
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
turns = fmt.conversation(detail["events"])
finished = status in ("completed", "rejected", "failed")
# When the agents' replies hold something to preview (a page, a picture, code), it opens beside the chat; the
# reply bar (st.chat_input below) stays outside the columns, pinned to the bottom of the page.
artifacts = preview.collect_artifacts(preview.model_replies(detail, turns))
conversation_column: AbstractContextManager[Any]
if artifacts:
    conversation_column, preview_column = st.columns([3, 2], gap="medium")
else:
    conversation_column, preview_column = nullcontext(), None

with conversation_column:
    attachments_by_reply: dict[Any, list[dict[str, Any]]] = {}
    for attachment in detail.get("attachments") or []:
        attachments_by_reply.setdefault(attachment.get("reply_id"), []).append(attachment)
    chat.user_message(detail["task"], caption=f"{requester} · {when(detail['created_at'], prefs)}", run_id=run_id,
                      images=attachments_by_reply.get(None), key="task")
    review_prompt = review.prompt_for(escalation) if escalation else None
    # The open review is the last turn that asked for one, when nothing (no decision) came after it.
    open_review = next((i for i in range(len(turns) - 1, -1, -1) if turns[i].get("escalation")), None)
    if review_prompt is None or (open_review is not None and open_review < len(turns) - 1):
        open_review = None
    for index, turn in enumerate(turns):
        if turn["role"] == "user":
            if turn.get("kind") == "reply":
                reply_id = turn["data"].get("reply_id")
                chat.user_message(turn["data"].get("message", ""),
                                  caption=f"{requester} · {when(turn.get('ts'), prefs)}", run_id=run_id,
                                  images=attachments_by_reply.get(reply_id) if reply_id is not None else None,
                                  key=f"reply-{index}")
            else:
                chat.decision_message(turn, prefs)
            continue
        last = index == len(turns) - 1
        if turn["events"] or turn.get("escalation") or (last and status in fmt.ACTIVE):
            chat.assistant_turn(turn, prefs, working=last and status in fmt.ACTIVE, position=index,
                                question=review_prompt.question if review_prompt and index == open_review else None)
        if turn.get("answer") and not (last and finished):  # the last answer comes from the run itself, below
            chat.answer_message(turn["answer"], key=f"answer-{index}")
    if finished:
        chat.final_message(detail)

if preview_column is not None:
    with preview_column:
        preview_panel.render_preview_panel(artifacts, scope=run_id)


# Review: the agent asks in the chat, the user taps a suggestion or types what to do instead ---------------
PENDING_REPLIES = "pending_replies"  # {run_id: text} typed during a review, sent once the run has stopped


def submit(decision: str, comment: str = "") -> bool:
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
        return False
    session.flash("Approved. The run continues." if decision == "approve" else "Rejected. The run stops.",
                  ":material/check_circle:" if decision == "approve" else ":material/block:")
    return True


@st.dialog("Confirm your decision")
def confirm(decision: str, label: str) -> None:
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
            submit(decision, label)
            st.rerun()


def toggle_context() -> None:
    st.session_state["review_context_open"] = not st.session_state.get("review_context_open", False)


def choose(suggestion: review.Suggestion) -> None:
    if suggestion.decision is None:
        return
    if prefs.confirm_decisions:
        confirm(suggestion.decision, suggestion.label)
    elif submit(suggestion.decision, suggestion.label):
        st.rerun()


def agent_context() -> None:
    context = escalation.get("context") or {}
    with st.chat_message("assistant", avatar=chat.AGENT_AVATAR):
        if context.get("instructions"):
            st.caption("Instructions from the supervisor")
            st.text(context["instructions"])
        for item in context.get("untrusted_context") or []:
            st.caption("Report or tool result (untrusted data)")
            st.code(item, language="json", wrap_lines=True)
        if not context.get("instructions") and not context.get("untrusted_context"):
            st.text("Nothing beyond the task and the steps above.")


if escalation and review_prompt:
    with conversation_column:  # the review continues the conversation, so it stays in the chat's column
        problem = st.session_state.pop("decision_problem", None)
        if problem:
            st.error(problem, icon=":material/error:")
        if st.session_state.get("review_context_open", False):
            agent_context()
        if session.can_decide(detail):
            with st.container(key="review-suggest", horizontal_alignment="right", gap="small"):
                for suggestion in review_prompt.suggestions:
                    icon = ":material/play_arrow:" if suggestion.decision == "approve" else None
                    if suggestion.decision is None:  # a callback, so the context shows above the chips on this click
                        st.button(suggestion.label, key=suggestion.key, width="content", on_click=toggle_context)
                    elif st.button(suggestion.label, key=suggestion.key, width="content", icon=icon):
                        choose(suggestion)
        else:
            st.caption("Only the person who started this run or an admin can answer this review.")


# Reply: the conversation continues with the same model ---------------------------------------------------
def send_reply(text: str, images: list[dict[str, str]] | None = None) -> None:
    try:
        with session.api() as client:
            client.reply(run_id, text, images=images)
    except ApiError as exc:
        if exc.status == 409:
            st.warning("ATHENA is still working on this run. Reply when it has finished.", icon=":material/schedule:")
        else:
            session.handle_api_error(exc)
        return
    session.refresh_user()  # a reply on a shared model uses one of today's free runs
    st.rerun()


owner = detail["created_by"] == session.user()["username"]
pending_replies: dict[str, str] = st.session_state.get(PENDING_REPLIES, {})
if run_id in pending_replies and status in ("completed", "rejected", "failed"):
    queued = pending_replies[run_id]
    st.session_state[PENDING_REPLIES] = {k: v for k, v in pending_replies.items() if k != run_id}
    if status == "failed":
        st.warning("The run failed before ATHENA could read your message.", icon=":material/error:")
    else:
        send_reply(queued)

paused_for_owner = bool(escalation and review_prompt and owner and session.can_decide(detail))
if owner and (status in ("completed", "rejected") or paused_for_owner):
    placeholder = review_prompt.chat_placeholder if paused_for_owner and review_prompt else "Reply to ATHENA"
    image_input = detail.get("image_input") or {}
    # Typing during a review rejects the step and sends the text once the run stops, so that path takes text only.
    can_attach = bool(image_input.get("vision")) and not paused_for_owner
    max_bytes = int(image_input.get("max_bytes") or 5 * 1024 * 1024)
    if can_attach:
        reply_value = st.chat_input(placeholder, key="reply", max_chars=4000, accept_file="multiple",
                                    file_type=attachments.FILE_TYPES,
                                    max_upload_size=attachments.upload_size_mb(max_bytes))
        st.caption(attachments.PROVIDER_NOTICE)
    else:
        reply_value = st.chat_input(placeholder, key="reply", max_chars=4000)
        if not paused_for_owner:
            st.caption(attachments.NO_VISION_NOTICE)
    reply_text, reply_files = attachments.read_chat_value(reply_value)
    if reply_value is not None:
        text = reply_text.strip()
        if text and paused_for_owner:
            # Typing instead of tapping a suggestion means "not this": stop the proposed step with the message
            # as the reason, then hand the same message to ATHENA once the run has stopped.
            if submit("reject", text):
                st.session_state[PENDING_REPLIES] = {**pending_replies, run_id: text}
                session.flash("Got it. ATHENA stops this step and picks up your message.", ":material/forum:")
                st.rerun()
        elif not paused_for_owner:
            submission = attachments.build_submission(
                reply_text, reply_files, vision=can_attach,
                max_images=int(image_input.get("max_per_message") or 4), max_bytes=max_bytes)
            if submission.error:
                st.warning(submission.error, icon=":material/image_not_supported:")
            elif submission.ready:
                send_reply(submission.text, submission.images or None)


# Live updates while the agents work ---------------------------------------------------------------------
def watch() -> None:
    try:
        with session.api() as client:
            latest = client.run(run_id)
    except ApiError:
        return
    if (latest["status"], len(latest["events"])) != (status, len(detail["events"])):
        st.rerun()


if status in fmt.ACTIVE and run_id in st.session_state.get(PENDING_REPLIES, {}):
    st.fragment(watch, run_every=2)()  # a typed message waits for the run to stop, even with auto-refresh off
elif status in fmt.ACTIVE and prefs.refresh_seconds:
    st.fragment(watch, run_every=prefs.refresh_seconds)()
