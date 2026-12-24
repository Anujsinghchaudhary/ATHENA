"""Skills & Agents: install skills from GitHub or an upload, and build custom agents saved in ATHENA's memory.

Skill and agent text comes from users and from GitHub, so it is shown with ``st.text`` and ``st.code``; widget
labels, captions and tooltips that show it pass through ``fmt.safe_label`` first.
"""

from typing import Any

import streamlit as st

from athena.agents import MAX_SKILLS_PER_RUN, compose_instructions
from athena.skills import InvalidSkill, skill_text_from_upload
from athena.ui import chat, session
from athena.ui import format as fmt
from athena.ui.client import ApiError, ApiUnavailable

TABS = ("Skills", "Agents")
BUILDER_KEYS = ("agent_name", "agent_description", "agent_role", "agent_rules", "agent_style", "agent_skills")
MAX_UPLOAD_MB = 5  # a skill folder is mostly text; the API caps SKILL.md itself (athena.skills.MAX_SKILL_BYTES)
GITHUB_PLACEHOLDER = "https://github.com/owner/repo/tree/main/skills/my-skill"
GITHUB_HELP = (
    "Accepted, with or without https://: a repository (github.com/owner/repo, uses its root SKILL.md), a folder "
    "(github.com/owner/repo/tree/branch/path), a file (github.com/owner/repo/blob/branch/path/SKILL.md), "
    "a raw.githubusercontent.com link, or the shorthand owner/repo/path."
)

session.show_flash()

try:
    with session.api() as api:
        runs = api.runs(limit=500, mine=chat.history_mine())
        skills = api.skills()
        agents = api.agents()
except ApiError as exc:
    session.handle_api_error(exc)
    st.stop()

chat.sidebar(runs, current_id=None)
skill_names = {s["id"]: s["name"] for s in skills}


def show_error(message: str, exc: ApiError) -> None:
    """An API failure next to the form that caused it. The API's detail is shown as plain text."""
    if exc.status == 401 or isinstance(exc, ApiUnavailable):
        session.handle_api_error(exc)
        return
    st.error(message, icon=":material/error:")
    st.text(exc.detail)


def saved(message: str) -> None:
    session.flash(message)
    st.rerun()


# Skills ---------------------------------------------------------------------------------------------------
def install_from_github() -> None:
    with st.container(border=True, key="skill-github"):
        st.markdown("**Install from GitHub**")
        url = st.text_input("GitHub address of the skill", key="skill_github_url", placeholder=GITHUB_PLACEHOLDER,
                            help=GITHUB_HELP, max_chars=500)
        if not st.button("Install", key="skill-install-github", icon=":material/download:", type="primary"):
            return
        if not url.strip():
            st.warning("Paste the GitHub address of a skill first.", icon=":material/link:")
            return
        try:
            with session.api() as client:
                skill = client.install_skill(url.strip())
        except ApiError as exc:
            show_error("The skill was not installed.", exc)
            return
        st.session_state.pop("skill_github_url", None)
        saved(fmt.skill_saved_message(skill, "Installed"))


def upload_skill() -> None:
    with st.container(border=True, key="skill-upload-box"):
        st.markdown("**Upload a skill**")
        uploaded = st.file_uploader("A SKILL.md file, or a .zip of the skill folder", type=["md", "zip"],
                                    key="skill_upload", max_upload_size=MAX_UPLOAD_MB)
        if not st.button("Upload", key="skill-upload", icon=":material/upload:", type="primary"):
            return
        if uploaded is None:
            st.warning("Choose a SKILL.md or .zip file first.", icon=":material/upload_file:")
            return
        try:
            text = skill_text_from_upload(uploaded.name, uploaded.getvalue())
        except InvalidSkill as problem:
            st.error("That file is not a skill.", icon=":material/error:")
            st.text(str(problem))
            return
        try:
            with session.api() as client:
                skill = client.upload_skill(text)
        except ApiError as exc:
            show_error("The skill was not saved.", exc)
            return
        saved(fmt.skill_saved_message(skill, "Saved"))


@st.dialog("Skill instructions", width="large")
def skill_dialog(skill_id: str) -> None:
    try:
        with session.api() as client:
            skill = client.skill(skill_id)
    except ApiError as exc:
        show_error("The skill could not be loaded.", exc)
        return
    st.text(skill["name"])
    st.caption("What ATHENA is told when this skill is chosen")
    st.code(skill["instructions"], language="markdown", wrap_lines=True)


def skill_card(skill: dict[str, Any]) -> None:
    skill_id = skill["id"]
    with st.container(border=True, key=f"skill-card-{skill_id}"):
        with st.container(horizontal=True, vertical_alignment="center", key=f"skill-head-{skill_id}"):
            st.text(skill["name"], width="stretch")
            text, color, icon = fmt.skill_source_badge(skill)
            st.badge(text, icon=icon, color=color)  # type: ignore[arg-type]
        st.text(skill["description"])
        with st.container(horizontal=True, vertical_alignment="center"):
            if st.button("View", key=f"skill-view-{skill_id}", icon=":material/visibility:", type="tertiary"):
                skill_dialog(skill_id)
            link = fmt.skill_source_link(skill)
            if link:
                st.link_button("Source", link, icon=":material/open_in_new:", type="tertiary")
            st.space("stretch")
            if st.button("Remove", key=f"skill-remove-{skill_id}", icon=":material/delete:", type="tertiary",
                         help="Also removes it from your agents. Runs already started keep their copy."):
                try:
                    with session.api() as client:
                        client.delete_skill(skill_id)
                except ApiError as exc:
                    show_error("The skill was not removed.", exc)
                    return
                saved(f"Removed {fmt.safe_label(skill['name'], 64)}.")


def skills_tab() -> None:
    st.caption("A skill is a SKILL.md file of instructions in the Agent Skills format. ATHENA stores the text "
               "only: it never runs scripts from a skill, and every action with side effects still needs a reviewer.")
    install_from_github()
    upload_skill()
    st.markdown("**Installed skills**")
    if not skills:
        st.caption("No skills installed yet.")
    for skill in skills:
        skill_card(skill)


# Agents ---------------------------------------------------------------------------------------------------
def clear_builder() -> None:
    for key in (*BUILDER_KEYS, "agent_editing"):
        st.session_state.pop(key, None)


def edit_agent(agent: dict[str, Any]) -> None:
    """on_click: load an agent into the builder (callbacks run before the widgets exist, so this may set them)."""
    for field in ("name", "description", "role", "rules", "style"):
        st.session_state[f"agent_{field}"] = agent.get(field) or ""
    st.session_state["agent_skills"] = [s for s in agent.get("skill_ids", []) if s in skill_names]
    st.session_state["agent_editing"] = agent["id"]


def save_agent(editing: dict[str, Any] | None) -> None:
    state = st.session_state
    fields = {
        "name": (state.get("agent_name") or "").strip(),
        "description": (state.get("agent_description") or "").strip(),
        "role": state.get("agent_role") or "",
        "rules": state.get("agent_rules") or "",
        "style": state.get("agent_style") or "",
        "skill_ids": list(state.get("agent_skills") or []),
    }
    if not fields["name"]:
        st.warning("Give the agent a name.", icon=":material/badge:")
        return
    try:
        with session.api() as client:
            agent = client.save_agent(fields, agent_id=editing["id"] if editing else None)
    except ApiError as exc:
        show_error("The agent was not saved.", exc)
        return
    clear_builder()
    saved(f"Saved {fmt.safe_label(agent['name'], 40)} to memory.")


def preview(name: str, role: str, rules: str, style: str, chosen: list[str]) -> None:
    st.caption("Preview: what ATHENA will be told")
    st.code(compose_instructions(name, role, rules, style) or "Fill in the fields above.", language="markdown",
            wrap_lines=True)
    if chosen:
        st.caption("Skills it brings")
        st.text(", ".join(skill_names[s] for s in chosen if s in skill_names))


def builder() -> None:
    editing = next((a for a in agents if a["id"] == st.session_state.get("agent_editing")), None)
    if editing is None:
        st.session_state.pop("agent_editing", None)  # the agent being edited was deleted
    # Drop skills removed since they were chosen, so the multiselect never holds an unknown option.
    chosen_before = st.session_state.get("agent_skills") or []
    if any(s not in skill_names for s in chosen_before):
        st.session_state["agent_skills"] = [s for s in chosen_before if s in skill_names]
    with st.container(border=True, key="agent-builder"):
        if editing:
            st.markdown("**Edit agent**")
            st.text(f"Editing {editing['name']}")
        else:
            st.markdown("**Build an agent from scratch**")
            st.caption("Give it a name, a role and rules. It steers ATHENA's supervisor, researcher and operator; "
                       "it cannot add tools or change the security rules.")
        name = st.text_input("Name", key="agent_name", max_chars=40, placeholder="Incident triager",
                             help="Letters, digits, spaces, dots, hyphens and underscores.")
        st.text_input("What it is for", key="agent_description", max_chars=200,
                      placeholder="Triage checkout incidents for the payments team")
        role = st.text_area("Role and goal", key="agent_role", max_chars=4000,
                            placeholder="You help the on-call engineer find the cause of an incident quickly.")
        rules = st.text_area("Rules to follow, one per line", key="agent_rules", max_chars=4000,
                             placeholder="Check the severity policy first\nCite the runbook you used")
        style = st.text_input("Answer style", key="agent_style", max_chars=1000,
                              placeholder="Short bullet points, the most likely cause first")
        chosen = st.multiselect("Skills", list(skill_names), key="agent_skills",
                                format_func=lambda s: fmt.safe_label(skill_names.get(s, ""), 40),
                                max_selections=MAX_SKILLS_PER_RUN,
                                placeholder="Choose skills" if skills else "No skills installed yet")
        preview(name, role, rules, style, chosen)
        with st.container(horizontal=True, horizontal_alignment="right"):
            if editing and st.button("Cancel", key="agent-cancel", type="tertiary"):
                clear_builder()
                st.rerun()
            if st.button("Save to memory", key="agent-save", icon=":material/save:", type="primary"):
                save_agent(editing)


def use_agent(agent_id: str) -> None:
    st.session_state["composer_agent"] = agent_id
    st.switch_page(chat.HOME_PAGE)


def delete_agent(agent: dict[str, Any]) -> None:
    try:
        with session.api() as client:
            client.delete_agent(agent["id"])
    except ApiError as exc:
        show_error("The agent was not deleted.", exc)
        return
    if st.session_state.get("agent_editing") == agent["id"]:
        clear_builder()
    if st.session_state.get("composer_agent") == agent["id"]:
        st.session_state.pop("composer_agent", None)
    saved(f"Deleted {fmt.safe_label(agent['name'], 40)}.")


def agent_card(agent: dict[str, Any]) -> None:
    agent_id = agent["id"]
    with st.container(border=True, key=f"agent-card-{agent_id}"):
        with st.container(key=f"agent-head-{agent_id}"):
            st.text(agent["name"])
        if agent.get("description"):
            st.text(agent["description"])
        names = [s["name"] for s in agent.get("skills", [])]
        st.caption("Skills" if names else "No skills")
        if names:
            st.text(", ".join(names))
        with st.container(horizontal=True, vertical_alignment="center"):
            if st.button("Use in a new run", key=f"agent-use-{agent_id}", icon=":material/play_arrow:"):
                use_agent(agent_id)
            st.button("Edit", key=f"agent-edit-{agent_id}", icon=":material/edit:", type="tertiary",
                      on_click=edit_agent, args=(agent,))
            st.space("stretch")
            if st.button("Delete", key=f"agent-delete-{agent_id}", icon=":material/delete:", type="tertiary",
                         help="Runs already started keep their copy."):
                delete_agent(agent)


def agents_tab() -> None:
    builder()
    st.markdown("**Saved agents**")
    if not agents:
        st.caption("No agents saved yet. Build one above.")
    for agent in agents:
        agent_card(agent)


# Page -----------------------------------------------------------------------------------------------------
st.markdown("## Skills & Agents")
memory = ("for this browser tab's session" if session.is_guest() else "for your account")
st.caption(f"What you save here stays in ATHENA's memory {memory}. Pick it for a run from the Agent menu "
           "beside reasoning effort in the composer.")
requested = st.session_state.get("library_tab")
skills_area, agents_area = st.tabs(list(TABS), default=requested if requested in TABS else TABS[0],
                                   key="library_tabs", on_change="rerun")
with skills_area:
    skills_tab()
with agents_area:
    agents_tab()
