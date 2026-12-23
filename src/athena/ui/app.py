"""ATHENA reviewer console (Streamlit).

Shows running and paused runs, the pending escalation with its context, and approve/reject controls. Every
action goes through the ATHENA API; the UI has no database access. Model output and tool results are
rendered as plain text or JSON, never as Markdown or HTML, so injected content cannot add links or images.

Run: ``streamlit run src/athena/ui/app.py``
"""

from __future__ import annotations

import json
import os
from typing import Any

import httpx2
import streamlit as st

API_URL = os.environ.get("ATHENA_API_URL", "http://localhost:8000")
ACTIVE = ("queued", "running")
PAUSED = ("awaiting_approval",)


def _client() -> httpx2.Client:
    return httpx2.Client(
        base_url=API_URL, headers={"Authorization": f"Bearer {st.session_state.get('token', '')}"}, timeout=15
    )


def _submit(run_id: str, escalation_id: str, decision: str) -> None:
    """Button callback: runs before the rerun, so the page below shows the updated run."""
    payload = {"escalation_id": escalation_id, "decision": decision, "comment": st.session_state.get("comment", "")}
    with _client() as client:
        response = client.post(f"/runs/{run_id}/decision", json=payload)
    if response.status_code == 202:
        st.session_state["flash"] = ("success", f"{decision.capitalize()}d escalation {escalation_id}.")
        st.session_state["comment"] = ""
    else:
        detail = response.json().get("detail") if response.headers.get("content-type", "").startswith(
            "application/json") else response.text
        st.session_state["flash"] = ("error", f"Decision failed (HTTP {response.status_code}): {detail}")


def _rows(runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "run": r["id"][:8],
            "status": r["status"],
            "provider": r["provider"],
            "steps": f"{r['step_count']}/{r['max_steps']}",
            "escalation": (r["pending_escalation"] or {}).get("kind", ""),
            "task": r["task"][:80],
            "updated": r["updated_at"][:19],
        }
        for r in runs
    ]


def main() -> None:
    st.set_page_config(page_title="ATHENA", layout="wide")
    st.title("ATHENA")

    with st.sidebar:
        st.text_input("API token", type="password", key="token")
        st.button("Refresh", key="refresh")
        st.caption(f"API: {API_URL}")

    if not st.session_state.get("token"):
        st.info("Enter your API token. Create one with: python -m athena.cli create-token --username <name> --role reviewer")
        st.stop()

    with _client() as client:
        me = client.get("/me")
        if me.status_code != 200:
            st.error("The API rejected this token.")
            st.stop()
        user = me.json()
        runs = client.get("/runs", params={"limit": 100}).json()
    st.sidebar.caption(f"Signed in as {user['username']} ({user['role']})")

    flash = st.session_state.pop("flash", None)
    if flash:
        (st.success if flash[0] == "success" else st.error)(flash[1])

    active = [r for r in runs if r["status"] in ACTIVE]
    paused = [r for r in runs if r["status"] in PAUSED]
    finished = [r for r in runs if r["status"] not in ACTIVE + PAUSED]

    left, right = st.columns(2)
    with left:
        st.subheader(f"Running ({len(active)})")
        st.dataframe(_rows(active), hide_index=True, width="stretch")
    with right:
        st.subheader(f"Paused for approval ({len(paused)})")
        st.dataframe(_rows(paused), hide_index=True, width="stretch")
    with st.expander(f"Finished ({len(finished)})"):
        st.dataframe(_rows(finished), hide_index=True, width="stretch")

    ordered = paused + active + finished
    if not ordered:
        st.caption("No runs yet. Start one with POST /runs.")
        return
    labels = {r["id"]: f"{r['id'][:8]} · {r['status']} · {r['task'][:60]}" for r in ordered}
    run_id = st.selectbox("Run", list(labels), format_func=labels.get, key="run_select")
    if run_id is None:
        return

    with _client() as client:
        detail = client.get(f"/runs/{run_id}").json()

    st.subheader(f"Run {detail['id']}")
    cols = st.columns(4)
    cols[0].metric("Status", detail["status"])
    cols[1].metric("Steps", f"{detail['step_count']}/{detail['max_steps']}")
    cols[2].metric("Provider", detail["provider"])
    cols[3].metric("Requested by", detail["created_by"])
    st.caption("Task")
    st.text(detail["task"])
    if detail.get("final_answer"):
        st.caption("Final answer (model output)")
        st.text(detail["final_answer"])
    if detail.get("error"):
        st.caption("Error")
        st.text(detail["error"])

    escalation = detail.get("pending_escalation")
    if detail["status"] == "awaiting_approval" and escalation:
        st.subheader("Pending escalation")
        st.text(f"{escalation['kind']} from {escalation['agent']}: {escalation['reason']}")
        if escalation.get("tool_calls"):
            st.caption("Proposed tool calls (exactly these run if you approve)")
            for call in escalation["tool_calls"]:
                st.code(json.dumps({"tool": call["name"], "arguments": call["arguments"]}, indent=2), language="json")
        st.caption("Context. Agent text and tool results are untrusted data.")
        st.json(escalation.get("context", {}), expanded=False)
        is_reviewer = user["role"] == "reviewer"
        if not is_reviewer:
            st.warning("Only users with the reviewer role can decide escalations.")
        st.text_area("Comment (optional)", key="comment", max_chars=2000)
        approve, reject = st.columns(2)
        approve.button(
            "Approve", key="approve", type="primary", disabled=not is_reviewer,
            on_click=_submit, args=(detail["id"], escalation["id"], "approve"),
        )
        reject.button(
            "Reject", key="reject", disabled=not is_reviewer,
            on_click=_submit, args=(detail["id"], escalation["id"], "reject"),
        )

    if detail.get("tool_executions"):
        st.subheader("Tool executions")
        st.dataframe(
            [
                {"tool": t["tool_name"], "call": t["tool_call_id"], "status": t["status"],
                 "executions": t["executions"], "replays": t["replays"]}
                for t in detail["tool_executions"]
            ],
            hide_index=True,
            width="stretch",
        )
    st.subheader("Timeline")
    st.dataframe(
        [{"time": e["ts"][11:19], "actor": e["actor"], "event": e["event"]} for e in detail["events"]],
        hide_index=True,
        width="stretch",
    )


main()
