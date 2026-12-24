"""The chat-style Streamlit console against the running stack: guests, sign-in, composer, history, roles, settings."""

from __future__ import annotations

import base64
import uuid

import httpx2
import pytest
from streamlit.testing.v1 import AppTest

from athena.samples import SAMPLE_TASK
from athena.ui import format as fmt
from tests.support import stack
from tests.support.console import (
    GUEST_BANNER,
    HOME_HEADING,
    captions,
    markdown,
    open_console,
    session_token,
)
from tests.support.console import sign_in as sign_in_with


def asks_for_review(at: AppTest) -> bool:
    """The run page asks the review as a chat question with suggestion chips (no review card)."""
    asked = any(t.value.startswith("Should I go ahead and ") for t in at.text)
    return asked and {"approve", "reject", "review-context"} <= {b.key for b in at.button}

GOOGLE_AUTH = {"client_id": "123.apps.googleusercontent.com", "client_secret": "test-secret",
               "cookie_secret": "c" * 48, "redirect_uri": "http://localhost:8501/oauth2callback",
               "server_metadata_url": "https://accounts.google.com/.well-known/openid-configuration",
               "expose_tokens": ["id"]}


def agent_maps(at: AppTest) -> list[str]:
    """The agent map SVGs on the page (shown with st.image as data URIs)."""
    prefix = "data:image/svg+xml;base64,"
    urls = [url for image in at.get("image") for url in image.value if url.startswith(prefix)]
    svgs = [base64.b64decode(url.removeprefix(prefix)).decode() for url in urls]
    return [svg for svg in svgs if 'class="mm-map' in svg]


console = open_console


def open_settings(at: AppTest) -> AppTest:
    at.button(key="open-settings").click().run()
    assert any(b.key == "save-preferences" for b in at.button)
    return at


def model_options(token: str) -> dict:
    return stack.Api(token).client.get("/models").json()


def pick_model(at: AppTest, token: str, ref: str) -> AppTest:
    """Click a row of the composer's model picker."""
    option = next(m for m in model_options(token)["models"] if m["ref"] == ref)
    return at.button(key=fmt.model_option_key(option)).click().run()


@pytest.fixture()
def fresh_reviewer(running_stack) -> tuple[str, str]:
    """A reviewer with default preferences (tests below change them)."""
    name = f"pytest-console-{uuid.uuid4().hex[:6]}"
    return name, stack.create_token(name, "reviewer")


def test_sign_in_rejects_a_bad_token_and_signs_out(fresh_reviewer):
    at = console()  # a visitor is a guest at once: no sign-in prompt
    assert any(GUEST_BANNER in c for c in captions(at))
    assert not any(m.startswith("## Welcome") for m in markdown(at))
    sign_in_with(at, "not-a-real-token")
    assert any("not accepted" in e.value for e in at.error)

    name, token = fresh_reviewer
    sign_in_with(at, token)
    assert HOME_HEADING in markdown(at)
    assert not any(GUEST_BANNER in c for c in captions(at))
    assert any(t.value == name for t in at.text)  # the account menu shows the name
    at.button(key="sign-out").click().run()  # account menu at the foot of the sidebar
    assert not at.exception, at.exception
    assert HOME_HEADING in markdown(at)
    assert any(GUEST_BANNER in c for c in captions(at))  # a new guest session
    assert any("signed out" in i.value for i in at.info)


def test_guest_starts_and_approves_their_own_run(running_stack):
    at = console()
    at.button(key="suggest-sample").click().run()
    assert not at.exception, at.exception
    run_id = at.query_params.get("id")
    assert run_id
    guest = stack.Api(session_token(at))
    detail = guest.wait_for(run_id, {"awaiting_approval"})
    assert detail["created_by"].startswith("guest:")
    at.button(key="refresh").click().run()
    assert asks_for_review(at)
    at.button(key="approve").click().run()  # opens the confirmation dialog (default preference)
    at.button(key="confirm-decision").click().run()
    assert not at.exception, at.exception
    assert any(t.value.startswith("Approved.") for t in at.toast), [t.value for t in at.toast]
    done = guest.wait_for(run_id, {"completed", "rejected", "failed"})
    assert done["status"] == "completed", done.get("error")
    me = guest.client.get("/me").json()
    assert (me["kind"], me["quota"]["used"]) == ("guest", 1)


def test_google_button_is_hidden_until_oauth_is_configured(running_stack):
    keys = ("google-sign-in", "account-google-sign-in")
    plain = console()
    assert not [b for b in plain.button if b.key in keys]
    configured = console(secrets={"auth": GOOGLE_AUTH})
    assert {b.key for b in configured.button if b.key in keys} == set(keys)


def test_start_a_run_from_the_composer_and_watch_it_pause(fresh_reviewer):
    name, token = fresh_reviewer
    at = console(token)
    pick_model(at, token, "anthropic")
    at.slider(key="composer_steps").set_value(10)
    at.chat_input(key="composer").set_value(SAMPLE_TASK).run()
    assert not at.exception, at.exception
    run_id = at.query_params.get("id")
    assert run_id
    assert any(f"Run {run_id.split('-')[0]}" in m for m in markdown(at))
    # The task is the first message of the conversation, and the run is now in the sidebar history.
    assert at.chat_message[0].name == "user"
    assert any(b.key == f"hist-{run_id}" for b in at.sidebar.button)
    # The live agent map is one click away on the run page the composer opened.
    assert any(b.key == "agent-map" and b.label == "Agent map" for b in at.button)
    at.button(key="agent-map").click().run()  # while the run is still working: the live fragment draws it
    assert not at.exception, at.exception
    assert agent_maps(at)
    api = stack.Api(token)
    detail = api.wait_for(run_id, {"awaiting_approval"})
    assert (detail["provider"], detail["max_steps"], detail["created_by"]) == ("anthropic", 10, name)
    assert detail["task"] == SAMPLE_TASK
    at.button(key="refresh").click().run()
    assert asks_for_review(at)
    assert any(b.key == f"review-{run_id}" for b in at.sidebar.button)  # listed under "Needs review"
    assert api.decide(run_id, detail["pending_escalation"]["id"], "reject", "test cleanup").status_code == 202


def test_auto_picks_a_free_model_and_effort_follows_the_model(fresh_reviewer):
    _, token = fresh_reviewer
    catalog = model_options(token)
    auto = next(m for m in catalog["models"] if m["ref"] == catalog["auto"]["ref"])
    assert auto["tier"] == "free"
    at = console(token)
    assert at.button(key="model-opt-auto").label.startswith("Auto")
    at.button(key="model-opt-auto").click().run()
    assert at.session_state["composer_model"] == "auto"
    effort = at.selectbox(key="composer_effort")
    assert effort.options == [fmt.effort_label(e) for e in auto["reasoning_efforts"]]
    at.chat_input(key="composer").set_value(SAMPLE_TASK).run()
    assert not at.exception, at.exception
    detail = stack.Api(token).run(at.query_params.get("id"))
    assert (detail["provider"], detail["model"]) == (auto["provider"], auto["model"])
    assert detail["reasoning_effort"] == auto["default_effort"]


def test_the_chosen_reasoning_effort_is_sent_with_the_run(fresh_reviewer):
    _, token = fresh_reviewer
    at = pick_model(console(token), token, "anthropic")
    effort = at.selectbox(key="composer_effort")
    assert not effort.disabled and "High" in effort.options
    effort.set_value("high")
    at.chat_input(key="composer").set_value(SAMPLE_TASK).run()
    assert not at.exception, at.exception
    detail = stack.Api(token).run(at.query_params.get("id"))
    assert (detail["provider"], detail["reasoning_effort"]) == ("anthropic", "high")


def test_agent_map_shows_who_works_and_when_the_run_should_finish(fresh_reviewer):
    _, token = fresh_reviewer
    reviewer = stack.Api(token)
    run_id = reviewer.create_run(SAMPLE_TASK)
    escalation = reviewer.wait_for(run_id, {"awaiting_approval"})["pending_escalation"]
    try:
        at = console(token)
        at.button(key=f"hist-{run_id}").click().run()
        at.button(key="agent-map").click().run()
        assert not at.exception, at.exception
        maps = agent_maps(at)
        assert len(maps) == 1
        assert 'class="mm-node mm-waiting" data-node="human_review"' in maps[0]
        # The proposed actions have not run, so Tools is not done.
        tools = maps[0].split('data-node="tools"')[1].split("</g>")[0]
        assert 'class="mm-node mm-idle" data-node="tools"' in maps[0]
        assert ">Proposed</text>" in tools and "Done" not in tools
        for label in ("Supervisor", "Researcher", "Operator", "Tools", "Human review", "Finalize"):
            assert f">{label}</text>" in maps[0]
        assert any(t.value == "Waiting for Human review: Actions need approval" for t in at.text)
        assert any("Paused for review" in c.value for c in at.caption)
        assert at.button(key="agent-map").label == "Hide agent map"
        at.button(key="agent-map").click().run()  # the same button closes it
        assert not agent_maps(at)
    finally:
        assert reviewer.decide(run_id, escalation["id"], "reject", "test cleanup").status_code == 202


def test_the_requester_can_reply_when_a_run_finishes(fresh_reviewer, api):
    _, token = fresh_reviewer
    reviewer = stack.Api(token)
    run_id = reviewer.create_run(SAMPLE_TASK)
    escalation = reviewer.wait_for(run_id, {"awaiting_approval"})["pending_escalation"]
    assert not any(c.key == "reply" for c in console(token).get("chat_input"))  # home page: the composer only
    at = console(token)
    at.button(key=f"hist-{run_id}").click().run()
    paused = [c for c in at.get("chat_input") if c.key == "reply"]  # paused: the chat offers another way
    assert [c.placeholder for c in paused] == ["Or tell ATHENA what to do instead"]
    assert reviewer.decide(run_id, escalation["id"], "approve").status_code == 202
    reviewer.wait_for(run_id, {"completed"})
    at.button(key="refresh").click().run()
    assert not at.get("iframe")  # a plain-text answer: no preview panel beside the chat
    at.chat_input(key="reply").set_value("Thanks. Who owns the ticket?").run()
    assert not at.exception, at.exception
    assert any(t.value == "Thanks. Who owns the ticket?" for t in at.text)  # shown as your message
    detail = reviewer.run(run_id)
    assert "follow_up_added" in [e["event"] for e in detail["events"]]
    reviewer.wait_for(run_id, {"completed", "failed"})  # replay has no recording for the reply: it fails

    other = console(api.token)  # an admin sees the run but cannot reply in someone else's conversation
    other.query_params["id"] = run_id
    other.switch_page("views/run.py").run()
    assert not [c for c in other.get("chat_input") if c.key == "reply"]


def test_typing_during_a_review_stops_the_step_and_hands_the_message_to_athena(fresh_reviewer):
    _, token = fresh_reviewer
    reviewer = stack.Api(token)
    run_id = reviewer.create_run(SAMPLE_TASK)
    reviewer.wait_for(run_id, {"awaiting_approval"})
    at = console(token)
    at.button(key=f"hist-{run_id}").click().run()
    assert asks_for_review(at)
    at.chat_input(key="reply").set_value("Only open the ticket, skip the notification.").run()
    assert not at.exception, at.exception
    reviewer.wait_for(run_id, {"rejected", "completed", "failed"})
    if not any(e["event"] == "follow_up_added" for e in reviewer.run(run_id)["events"]):
        at.button(key="refresh").click().run()  # the run has stopped: the message goes to ATHENA as a reply
        assert not at.exception, at.exception
    events = reviewer.run(run_id)["events"]
    decided = [e["data"] for e in events if e["event"] == "approval_decided"]
    assert [(d["decision"], d["comment"]) for d in decided] == [
        ("reject", "Only open the ticket, skip the notification.")]  # stopped, with the message as the reason
    replies = [e["data"]["message"] for e in events if e["event"] == "follow_up_added"]
    assert replies == ["Only open the ticket, skip the notification."]  # then handed to ATHENA, once
    reviewer.wait_for(run_id, {"completed", "failed"})  # replay has no recording for the reply: it fails


def test_suggestion_starts_the_recorded_task(fresh_reviewer):
    _, token = fresh_reviewer
    at = console(token)
    at.button(key="suggest-sample").click().run()
    run_id = at.query_params.get("id")
    api = stack.Api(token)
    detail = api.wait_for(run_id, {"awaiting_approval"})
    assert detail["task"] == SAMPLE_TASK
    assert api.decide(run_id, detail["pending_escalation"]["id"], "reject", "test cleanup").status_code == 202


def test_users_see_and_decide_only_their_own_runs(api, requester_token):
    requester = stack.Api(requester_token)
    own = requester.create_run(SAMPLE_TASK)
    others = api.create_run(SAMPLE_TASK)  # a reviewer's run
    own_escalation = requester.wait_for(own, {"awaiting_approval"})["pending_escalation"]
    other_escalation = api.wait_for(others, {"awaiting_approval"})["pending_escalation"]
    try:
        at = console(requester_token)
        assert any(b.key == "home-review" for b in at.button)  # their own run waits for them
        assert not any(b.key == f"hist-{others}" for b in at.sidebar.button)
        at.button(key=f"hist-{own}").click().run()
        assert asks_for_review(at)
        assert {"approve", "reject"} <= {b.key for b in at.button}
        at.button(key="reject").click().run()
        at.button(key="confirm-decision").click().run()
        assert any(t.value.startswith("Rejected.") for t in at.toast)

        at.query_params["id"] = others  # a link to someone else's run
        at.switch_page("views/run.py").run()
        assert any(w.value.startswith("Not found") for w in at.warning)
        assert not any(b.key in ("approve", "reject") for b in at.button)
    finally:
        api.decide(others, other_escalation["id"], "reject", "test cleanup")
        api.decide(own, own_escalation["id"], "reject", "test cleanup")  # 409 when the console already did


def test_preferences_are_saved_per_user_and_apply_on_the_next_sign_in(fresh_reviewer):
    _, token = fresh_reviewer
    at = open_settings(console(token))
    at.segmented_control(key="pref_refresh").set_value(0)
    at.segmented_control(key="pref_page_size").set_value(10)
    at.segmented_control(key="pref_time").set_value("absolute")
    at.segmented_control(key="pref_provider").set_value("anthropic")
    at.toggle(key="pref_confirm").set_value(False)
    at.button(key="save-preferences").click().run()
    assert any(t.value == "Preferences saved." for t in at.toast)

    stored = httpx2.get(f"{stack.api_url()}/me", headers={"Authorization": f"Bearer {token}"}, timeout=10).json()
    assert stored["preferences"] == {"refresh_seconds": 0, "default_view": "all", "page_size": 10,
                                     "time_format": "absolute", "confirm_decisions": False,
                                     "default_provider": "anthropic"}

    again = console(token)  # a new browser session
    assert again.session_state["composer_model"] == "anthropic"  # the preferred provider is preselected
    open_settings(again)
    assert again.toggle(key="pref_confirm").value is False
    again.button(key="restore-defaults").click().run()
    restored = httpx2.get(f"{stack.api_url()}/me", headers={"Authorization": f"Bearer {token}"}, timeout=10).json()
    assert restored["preferences"]["confirm_decisions"] is True
    assert restored["preferences"]["default_provider"] == "server"


def test_without_confirmation_a_decision_is_recorded_in_one_click(fresh_reviewer):
    _, token = fresh_reviewer
    reviewer = stack.Api(token)
    assert reviewer.client.put("/me/preferences", json={"confirm_decisions": False}).status_code == 200
    run_id = reviewer.create_run(SAMPLE_TASK)
    reviewer.wait_for(run_id, {"awaiting_approval"})
    at = console(token)
    at.button(key=f"hist-{run_id}").click().run()
    at.button(key="reject").click().run()
    assert not any(b.key == "confirm-decision" for b in at.button)
    assert any(t.value.startswith("Rejected.") for t in at.toast)
    assert reviewer.wait_for(run_id, {"rejected"})["status"] == "rejected"


def test_settings_show_the_server_configuration_without_secrets(fresh_reviewer):
    _, token = fresh_reviewer
    at = open_settings(console(token))
    texts = [t.value for t in at.text]
    assert "OpenAI · gpt-6.2-sol" in texts and "Anthropic · claude-sonnet-5-6" in texts
    assert any(t.startswith("12 LLM calls per approval") for t in texts)
    config = httpx2.get(f"{stack.api_url()}/config", headers={"Authorization": f"Bearer {token}"}, timeout=10).json()
    assert config["llm_mode"] == "replay"
    assert set(config["providers"]["openai"]) == {"model", "key_configured"}


def test_sidebar_search_filters_the_history(fresh_reviewer):
    _, token = fresh_reviewer
    reviewer = stack.Api(token)
    marker = f"ledger concurrency test: {uuid.uuid4().hex}"  # unrecorded task: the run fails fast
    run_id = reviewer.create_run(marker)
    reviewer.wait_for(run_id, {"failed"})
    at = console(token)
    at.sidebar.text_input(key="history_search").input(marker[-12:]).run()
    keys = [b.key for b in at.sidebar.button if b.key and b.key.startswith("hist-")]
    assert keys == [f"hist-{run_id}"]


@pytest.mark.parametrize(
    "body",
    [{"refresh_seconds": 7}, {"page_size": 1000}, {"default_view": "everything"}, {"theme": "neon"}],
)
def test_invalid_preferences_are_rejected(fresh_reviewer, body):
    _, token = fresh_reviewer
    response = httpx2.put(f"{stack.api_url()}/me/preferences", json=body,
                          headers={"Authorization": f"Bearer {token}"}, timeout=10)
    assert response.status_code == 422


def test_step_budget_cannot_exceed_the_server_limit(api):
    response = api.client.post("/runs", json={"task": SAMPLE_TASK, "max_steps": 13})
    assert response.status_code == 422
