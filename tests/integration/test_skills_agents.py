"""Skills and custom agents end to end: install, build an agent, run a task with them, and ownership guards."""

from __future__ import annotations

import uuid

from athena import skills
from athena.agents import MAX_AGENTS_PER_USER, MAX_SKILLS_PER_RUN
from athena.samples import SAMPLE_TASK
from athena.ui import format as fmt
from tests.support import stack
from tests.support.console import HOME_HEADING, markdown, open_console, session_token


def _skill_md(name: str, body: str = "Check the severity policy before acting.") -> str:
    return f"---\nname: {name}\ndescription: Triage incidents first.\nlicense: MIT\n---\n# Triage\n\n{body}\n"


def _guest() -> stack.Api:
    return stack.Api(stack.start_guest())


def test_skills_and_agents_drive_a_run(api, db):
    name = f"triage-{uuid.uuid4().hex[:8]}"
    first = api.client.post("/skills", json={"content": _skill_md(name)})
    assert first.status_code == 201, first.text
    skill = first.json()
    assert (skill["name"], skill["source"], skill["source_url"]) == (name, "upload", None)
    assert skill["created"] is True

    again = api.client.post("/skills", json={"content": _skill_md(name, "Page the on-call lead.")})
    assert again.status_code == 200, again.text
    assert again.json()["id"] == skill["id"]
    assert again.json()["created"] is False  # the console says it replaced the skill of the same name
    assert "Page the on-call lead." in again.json()["instructions"]

    assert api.client.post("/skills", json={"content": "no frontmatter here"}).status_code == 422
    refused = api.client.post("/skills/github", json={"url": "https://example.com/x"})
    assert refused.status_code == 422, refused.text
    refused = api.client.post("/skills/github", json={"url": "example.com/acme/skills"})
    assert refused.status_code == 422 and "Only github.com" in refused.json()["detail"], refused.text

    listed = {s["id"]: s for s in api.client.get("/skills").json()}
    assert "instructions" not in listed[skill["id"]] and listed[skill["id"]]["chars"] > 0
    full = api.client.get(f"/skills/{skill['id']}").json()
    assert "Page the on-call lead." in full["instructions"]

    agent_name = f"Pager Pal {uuid.uuid4().hex[:6]}"
    fields = {"name": agent_name, "description": "On-call helper", "role": "You help the on-call engineer.",
              "rules": "Be brief\nCite runbooks", "style": "Bullets.", "skill_ids": [skill["id"]]}
    created = api.client.post("/agents", json=fields)
    assert created.status_code == 201, created.text
    agent = created.json()
    assert agent["instructions"] == (f"You are {agent_name}. You help the on-call engineer.\n\nRules:\n- Be brief\n"
                                     "- Cite runbooks\n\nAnswer style: Bullets.")
    assert agent["skills"] == [{"id": skill["id"], "name": name}]
    assert api.client.post("/agents", json={**fields, "name": agent_name.upper()}).status_code == 409
    assert api.client.post("/agents", json={**fields, "name": "<b>bad</b>"}).status_code == 422
    updated = api.client.put(f"/agents/{agent['id']}", json={**fields, "style": "Short paragraphs."})
    assert updated.status_code == 200, updated.text
    assert updated.json()["instructions"].endswith("Answer style: Short paragraphs.")
    assert agent["id"] in {a["id"] for a in api.client.get("/agents").json()}

    response = api.client.post("/runs", json={"task": SAMPLE_TASK, "agent_id": agent["id"],
                                              "skill_ids": [skill["id"]]})
    assert response.status_code == 201, response.text
    summary = response.json()
    assert summary["agent"] == {"id": agent["id"], "name": agent_name}
    assert summary["skills"] == [name]  # the agent's skill and the extra one are the same skill
    run_id = summary["id"]
    profile = db.execute("SELECT agent_profile FROM runs WHERE id = %s", (run_id,)).fetchone()["agent_profile"]
    assert profile["agent"]["instructions"].endswith("Answer style: Short paragraphs.")
    assert [s["name"] for s in profile["skills"]] == [name]
    assert "Page the on-call lead." in profile["skills"][0]["instructions"]
    try:
        # Replay answers only when the prompts keep their first line, so this proves the profile was appended.
        detail = api.wait_for(run_id, {"awaiting_approval", "failed"})
        assert detail["status"] == "awaiting_approval", detail.get("error")
    finally:
        pending = api.run(run_id).get("pending_escalation")
        if pending:
            api.decide(run_id, pending["id"], "reject", "skills test cleanup")

    assert api.client.delete(f"/skills/{skill['id']}").status_code == 204
    assert api.client.get(f"/skills/{skill['id']}").status_code == 404
    after = next(a for a in api.client.get("/agents").json() if a["id"] == agent["id"])
    assert (after["skills"], after["skill_ids"]) == ([], [])
    stored = db.execute("SELECT skill_ids FROM custom_agents WHERE id = %s", (agent["id"],)).fetchone()["skill_ids"]
    assert stored == []
    # The run keeps its snapshot.
    assert api.run(run_id)["skills"] == [name]
    assert api.client.delete(f"/agents/{agent['id']}").status_code == 204
    assert api.client.delete(f"/agents/{agent['id']}").status_code == 404


def test_skills_and_agents_are_private(running_stack):
    owner, other = _guest(), _guest()
    skill = owner.client.post("/skills", json={"content": _skill_md("private-skill")}).json()
    agent = owner.client.post("/agents", json={"name": "Private agent", "skill_ids": [skill["id"]]}).json()

    assert other.client.get("/skills").json() == []
    assert other.client.get("/agents").json() == []
    assert other.client.get(f"/skills/{skill['id']}").status_code == 404
    assert other.client.delete(f"/skills/{skill['id']}").status_code == 404
    assert other.client.put(f"/agents/{agent['id']}", json={"name": "Taken"}).status_code == 404
    assert other.client.delete(f"/agents/{agent['id']}").status_code == 404
    borrowed = other.client.post("/agents", json={"name": "Borrower", "skill_ids": [skill["id"]]})
    assert borrowed.status_code == 422 and "unknown skill" in borrowed.json()["detail"]
    for body in ({"skill_ids": [skill["id"]]}, {"agent_id": agent["id"]}):
        refused = other.client.post("/runs", json={"task": SAMPLE_TASK, **body})
        assert refused.status_code == 422, refused.text
    assert other.client.get("/runs").json() == []  # nothing was created

    # Another user may use the same names.
    assert other.client.post("/skills", json={"content": _skill_md("private-skill")}).status_code == 201
    assert other.client.post("/agents", json={"name": "Private agent"}).status_code == 201
    assert owner.client.get(f"/skills/{skill['id']}").status_code == 200


def test_profile_size_is_checked_when_an_agent_is_saved_and_when_a_run_starts(running_stack):
    guest = _guest()
    body = "x" * (skills.MAX_SKILL_BYTES - 200)
    ids = []
    for index in range(2):
        response = guest.client.post("/skills", json={"content": _skill_md(f"big-{index}", body)})
        assert response.status_code == 201, response.text
        ids.append(response.json()["id"])
    # One skill at the size cap always fits; two of them together are over the run profile cap.
    assert guest.client.post("/agents", json={"name": "One big", "skill_ids": ids[:1]}).status_code == 201
    too_big = guest.client.post("/agents", json={"name": "Two big", "skill_ids": ids})
    assert too_big.status_code == 422 and "too long" in too_big.json()["detail"], too_big.text
    refused = guest.client.post("/runs", json={"task": SAMPLE_TASK, "skill_ids": ids})
    assert refused.status_code == 422 and "too long" in refused.json()["detail"], refused.text
    assert guest.client.get("/runs").json() == []


def test_per_user_and_per_run_limits(running_stack):
    guest = _guest()
    ids = []
    for index in range(skills.MAX_SKILLS_PER_USER):
        response = guest.client.post("/skills", json={"content": _skill_md(f"skill-{index:02d}")})
        assert response.status_code == 201, response.text
        ids.append(response.json()["id"])
    over = guest.client.post("/skills", json={"content": _skill_md("one-too-many")})
    assert over.status_code == 422 and "remove one first" in over.json()["detail"], over.text
    # Updating a skill the user already has is not a new one.
    assert guest.client.post("/skills", json={"content": _skill_md("skill-00", "New text.")}).status_code == 200

    agent = guest.client.post("/agents", json={"name": "Six skills", "skill_ids": ids[:6]}).json()
    too_many = guest.client.post("/runs", json={"task": SAMPLE_TASK, "agent_id": agent["id"],
                                                "skill_ids": ids[6:6 + MAX_SKILLS_PER_RUN - 5]})
    assert too_many.status_code == 422 and "at most" in too_many.json()["detail"], too_many.text
    assert guest.client.get("/runs").json() == []

    for index in range(MAX_AGENTS_PER_USER - 1):
        assert guest.client.post("/agents", json={"name": f"Agent {index}"}).status_code == 201
    extra = guest.client.post("/agents", json={"name": "Agent extra"})
    assert extra.status_code == 422 and "remove one first" in extra.json()["detail"], extra.text


def test_console_skills_and_agents_page_and_composer_agent_dropdown(running_stack):
    at = open_console()
    guest = stack.Api(session_token(at))
    first = guest.client.post("/skills", json={"content": _skill_md("console-triage")}).json()

    at.button(key="sidebar-library").click().run()
    assert not at.exception, at.exception
    assert "## Skills & Agents" in markdown(at)
    assert [tab.label for tab in at.tabs] == ["Skills", "Agents"]
    assert any(t.value == "console-triage" for t in at.text)
    keys = {b.key for b in at.button}
    assert {f"skill-remove-{first['id']}", "skill-install-github", "skill-upload", "agent-save"} <= keys

    # A non-GitHub address is refused before any network call, and nothing is installed.
    at.text_input(key="skill_github_url").input("https://example.com/skill")
    at.button(key="skill-install-github").click().run()
    assert not at.exception, at.exception
    assert any("not installed" in e.value for e in at.error)
    assert len(guest.client.get("/skills").json()) == 1

    # Upload a SKILL.md through the file uploader.
    upload = _skill_md("console-extra", "Write the summary first.").encode()
    at.file_uploader(key="skill_upload").set_value(("SKILL.md", upload, "text/markdown"))
    at.button(key="skill-upload").click().run()
    assert not at.exception, at.exception
    second = next(s for s in guest.client.get("/skills").json() if s["name"] == "console-extra")
    assert (second["source"], second["description"]) == ("upload", "Triage incidents first.")

    # Build an agent from scratch and save it to memory.
    agent_name = f"Console Pal {uuid.uuid4().hex[:6]}"
    at.text_input(key="agent_name").input(agent_name)
    at.text_area(key="agent_role").input("You help the on-call engineer.")
    at.text_area(key="agent_rules").input("Be brief\nCite runbooks")
    at.multiselect(key="agent_skills").select(first["id"])
    at.run()
    assert any("Rules:\n- Be brief\n- Cite runbooks" in c.value for c in at.code)  # the live preview
    at.button(key="agent-save").click().run()
    assert not at.exception, at.exception
    agent = next(a for a in guest.client.get("/agents").json() if a["name"] == agent_name)
    assert agent["skill_ids"] == [first["id"]]
    assert agent["instructions"].startswith(f"You are {agent_name}. You help the on-call engineer.")
    assert any(t.value == agent_name for t in at.text)
    assert at.text_input(key="agent_name").value == ""  # the builder is cleared after saving

    # Edit it: the builder loads the saved fields, and saving updates the same agent.
    at.button(key=f"agent-edit-{agent['id']}").click().run()
    assert any(t.value == f"Editing {agent_name}" for t in at.text)
    assert at.text_input(key="agent_name").value == agent_name
    at.text_input(key="agent_style").input("Bullets.")
    at.button(key="agent-save").click().run()
    assert not at.exception, at.exception
    edited = next(a for a in guest.client.get("/agents").json() if a["id"] == agent["id"])
    assert edited["instructions"].endswith("Answer style: Bullets.")

    # View a skill's instructions.
    at.button(key=f"skill-view-{first['id']}").click().run()
    assert any("Check the severity policy before acting." in c.value for c in at.code)

    # "Use in a new run" opens the composer with the agent chosen; its Agent dropdown lists ATHENA, the saved
    # agent and every installed skill.
    at.button(key=f"agent-use-{agent['id']}").click().run()
    assert not at.exception, at.exception
    assert HOME_HEADING in markdown(at)
    assert at.session_state["composer_agent"] == agent["id"]
    keys = {b.key for b in at.button}
    assert {fmt.agent_option_key(None), fmt.agent_option_key(agent["id"]), "composer-build-agent"} <= keys
    at.button(key=fmt.agent_option_key(None)).click().run()
    checkboxes = {c.key for c in at.checkbox}
    assert {fmt.skill_option_key(first["id"]), fmt.skill_option_key(second["id"])} <= checkboxes

    at.button(key=fmt.agent_option_key(agent["id"])).click().run()
    included = at.checkbox(key=f"{fmt.skill_option_key(first['id'])}-agent")
    assert included.value and included.disabled  # the agent's own skill
    at.checkbox(key=fmt.skill_option_key(second["id"])).check()
    at.chat_input(key="composer").set_value(SAMPLE_TASK).run()
    assert not at.exception, at.exception
    run_id = at.query_params.get("id")
    assert run_id
    summary = guest.client.get(f"/runs/{run_id}").json()
    assert summary["agent"] == {"id": agent["id"], "name": agent_name}
    assert summary["skills"] == ["console-triage", "console-extra"]
    assert any(t.value == agent_name for t in at.text)  # the run's Details popover
    try:
        detail = guest.wait_for(run_id, {"awaiting_approval", "failed"})
        assert detail["status"] == "awaiting_approval", detail.get("error")
    finally:
        pending = guest.run(run_id).get("pending_escalation")
        if pending:
            guest.decide(run_id, pending["id"], "reject", "console skills test cleanup")

    # Delete the agent and remove a skill from the Skills & Agents page.
    at.button(key="sidebar-library").click().run()
    at.button(key=f"agent-delete-{agent['id']}").click().run()
    assert not at.exception, at.exception
    assert guest.client.get("/agents").json() == []
    at.button(key=f"skill-remove-{second['id']}").click().run()
    assert not at.exception, at.exception
    assert [s["id"] for s in guest.client.get("/skills").json()] == [first["id"]]
    assert guest.client.get(f"/runs/{run_id}").json()["skills"] == ["console-triage", "console-extra"]  # snapshot


def test_composer_agent_dropdown_without_skills_links_to_the_library(running_stack):
    at = open_console()
    assert "No skills installed yet." in [c.value for c in at.caption]
    at.button(key="composer-install-skills").click().run()
    assert not at.exception, at.exception
    assert "## Skills & Agents" in markdown(at)
    assert "No skills installed yet." in [c.value for c in at.caption]
    at.button(key="sidebar-new").click().run()
    at.button(key="composer-build-agent").click().run()
    assert at.session_state["library_tab"] == "Agents"
    assert any(b.key == "agent-save" for b in at.button)
