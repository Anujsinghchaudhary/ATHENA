"""API connections end to end: add and verify a provider, see its models, run a task on it, and the guards."""

from __future__ import annotations

import os
import uuid

import httpx2
import pytest
from streamlit.testing.v1 import AppTest

from athena.samples import SAMPLE_TASK
from tests.support import stack
from tests.support.fake_provider import API_KEY, MODELS, FakeProvider
from tests.support.paths import REPO_ROOT
from tests.support.scenario import EXPECTED_LLM_CALLS, FINAL_ANSWER

UI_SCRIPT = REPO_ROOT / "src" / "athena" / "ui" / "app.py"


@pytest.fixture()
def provider():
    with FakeProvider() as fake:
        yield fake


def _add(api: stack.Api, base_url: str, key: str = API_KEY, preset: str = "custom", name: str | None = None):
    return api.client.post("/connections", json={"preset": preset, "name": name or f"Fake {uuid.uuid4().hex[:6]}",
                                                 "base_url": base_url, "api_key": key}, timeout=60)


def test_verify_reports_success_and_failure_without_saving(api, provider):
    ok = api.client.post("/connections/test", json={"preset": "custom", "base_url": provider.base_url,
                                                     "api_key": API_KEY}, timeout=60).json()
    assert ok == {"ok": True, "message": "Connected · 2 models", "models": MODELS, "status_code": 200}
    bad = api.client.post("/connections/test", json={"preset": "custom", "base_url": provider.base_url,
                                                      "api_key": "wrong-key-123456"}, timeout=60).json()
    assert bad["ok"] is False and bad["message"] == "The provider rejected the API key."
    assert all(c["base_url"] != provider.base_url for c in api.client.get("/connections").json())


def test_a_run_on_a_connected_provider_completes(api, provider, db):
    created = _add(api, provider.base_url)
    assert created.status_code == 201, created.text
    connection = created.json()
    assert (connection["status"], connection["models"], connection["runnable"]) == ("connected", MODELS, True)
    assert connection["api_key_hint"] == "…6789" and "api_key" not in connection

    models = api.client.get("/models").json()["models"]
    ref = f"connection:{connection['id']}/fake-llm-1"
    assert ref in [m["ref"] for m in models]

    response = api.client.post("/runs", json={"task": SAMPLE_TASK, "model_ref": ref})
    assert response.status_code == 201, response.text
    run_id = response.json()["id"]
    detail = api.wait_for(run_id, {"awaiting_approval", "failed"})
    assert detail["status"] == "awaiting_approval", detail.get("error")
    assert (detail["provider"], detail["model"]) == ("custom", "fake-llm-1")
    # Active runs keep their connection.
    assert api.client.delete(f"/connections/{connection['id']}").status_code == 409
    assert api.decide(run_id, detail["pending_escalation"]["id"], "approve").status_code == 202
    done = api.wait_for(run_id, {"completed", "failed"})
    assert done["status"] == "completed", done.get("error")
    assert done["final_answer"] == FINAL_ANSWER

    chats = provider.chat_requests()
    assert len(chats) == EXPECTED_LLM_CALLS
    assert all(r["authorization"] == f"Bearer {API_KEY}" for r in chats)  # the worker decrypted the stored key
    assert stack.count_rows(db, "tickets", run_id) == 1
    stored = db.execute("SELECT api_key_encrypted FROM provider_connections WHERE id = %s",
                        (connection["id"],)).fetchone()["api_key_encrypted"]
    assert API_KEY not in stored and stored.startswith("gAAAA")  # Fernet token, not the key
    assert api.client.delete(f"/connections/{connection['id']}").status_code == 204


def test_connection_names_are_unique_ignoring_case(api, provider):
    name = f"Dup {uuid.uuid4().hex[:6]}"
    first = _add(api, provider.base_url, name=name)
    assert first.status_code == 201, first.text
    second = _add(api, provider.base_url, name=name.upper())
    assert second.status_code == 409 and "already exists" in second.json()["detail"]
    assert sum(c["name"].lower() == name.lower() for c in api.client.get("/connections").json()) == 1
    api.client.delete(f"/connections/{first.json()['id']}")


def test_reverify_records_a_revoked_key(api, provider, db):
    connection = _add(api, provider.base_url).json()
    db.execute("UPDATE provider_connections SET api_key_encrypted = %s WHERE id = %s",
               (_encrypt_in_api("revoked-key-0000"), connection["id"]))
    outcome = api.client.post(f"/connections/{connection['id']}/verify", timeout=60).json()
    assert outcome["result"]["ok"] is False
    assert outcome["connection"]["status"] == "failed"
    assert outcome["connection"]["models"] == MODELS  # kept, but the connection no longer offers them
    assert not any(m["connection_id"] == connection["id"] for m in api.client.get("/models").json()["models"])
    api.client.delete(f"/connections/{connection['id']}")


def _encrypt_in_api(plaintext: str) -> str:
    return stack.compose(
        "exec", "-T", "api", "python", "-c",
        f"from athena.config import get_settings; from athena.connections.secrets import encrypt; "
        f"print(encrypt(get_settings(), {plaintext!r}))",
    ).strip().splitlines()[-1]


def test_kiro_connects_but_cannot_run_tasks(api):
    with FakeProvider(kiro=True) as kiro:
        connection = _add(api, kiro.base_url, preset="kiro", name=f"Kiro Crew {uuid.uuid4().hex[:4]}").json()
    assert connection["status"] == "connected" and connection["runnable"] is False
    assert connection["models"] == ["bot_research", "kiro_default"]
    assert not any(m["connection_id"] == connection["id"] for m in api.client.get("/models").json()["models"])
    refused = api.client.post("/runs", json={"task": SAMPLE_TASK,
                                             "model_ref": f"connection:{connection['id']}/kiro_default"})
    assert refused.status_code == 422 and "cannot run ATHENA tasks" in refused.json()["detail"]
    api.client.delete(f"/connections/{connection['id']}")


@pytest.mark.parametrize(
    ("base_url", "fragment"),
    [("http://postgres:5432", "ATHENA service"), ("http://localhost:8000/v1", "ATHENA service"),
     ("http://127.0.0.1:8000/v1", "loopback"), ("http://169.254.169.254/latest", "link-local"),
     ("file:///etc/passwd", "https://")],
)
def test_internal_urls_are_refused(api, base_url, fragment):
    result = api.client.post("/connections/test", json={"preset": "custom", "base_url": base_url, "api_key": "k"},
                             timeout=60).json()
    assert result["ok"] is False and fragment in result["message"]
    assert _add(api, base_url, key="k").status_code == 422


def test_only_reviewers_manage_connections(requester_token, provider):
    requester = stack.Api(requester_token)
    assert requester.client.post("/connections", json={"preset": "custom", "base_url": provider.base_url,
                                                        "api_key": API_KEY}).status_code == 403
    assert requester.client.post("/connections/test", json={"preset": "groq", "api_key": "x"}).status_code == 403
    assert requester.client.get("/models").status_code == 200
    assert requester.client.get("/providers").status_code == 200


def test_console_adds_a_provider_with_verify_and_lists_its_models(reviewer_token, provider):
    os.environ["ATHENA_API_URL"] = stack.api_url()
    at = AppTest.from_file(str(UI_SCRIPT), default_timeout=60)
    at.run()
    at.text_input(key="sign_in_token").input(reviewer_token)
    at.button(key="sign-in").click().run()
    at.button(key="home-add-api").click().run()  # opens Settings on the API connections tab
    at.button(key="tile-custom").click().run()
    name = f"Local fake {uuid.uuid4().hex[:4]}"
    at.text_input(key="conn_name").input(name)
    at.text_input(key="conn_url").input(provider.base_url)
    at.text_input(key="conn_key").input(API_KEY)
    assert at.button(key="conn-save").disabled  # Save needs a successful Verify
    at.button(key="conn-verify").click().run()
    assert not at.exception, at.exception
    assert any(b.value.startswith(":green-badge[:material/check_circle: Connected]") for b in at.markdown)
    assert any(t.value == "Connected · 2 models" for t in at.text)
    assert not at.button(key="conn-save").disabled
    at.button(key="conn-save").click().run()
    assert any(t.value.startswith(f"{name} connected.") for t in at.text)

    # Saving a second connection under the same name is refused with a message, and the form stays open.
    at.button(key="tile-custom").click().run()
    at.text_input(key="conn_name").input(name)
    at.text_input(key="conn_url").input(provider.base_url)
    at.text_input(key="conn_key").input(API_KEY)
    at.button(key="conn-verify").click().run()
    at.button(key="conn-save").click().run()
    assert any("already exists" in e.value for e in at.error), [e.value for e in at.error]

    connections = httpx2.get(f"{stack.api_url()}/connections", headers={"Authorization": f"Bearer {reviewer_token}"},
                             timeout=10).json()
    saved = next(c for c in connections if c["name"] == name)
    # A fresh page shows the new models in the composer's dropdown.
    home = AppTest.from_file(str(UI_SCRIPT), default_timeout=60)
    home.run()
    home.text_input(key="sign_in_token").input(reviewer_token)
    home.button(key="sign-in").click().run()
    dropdown = home.selectbox(key="composer_model")
    assert f"connection:{saved['id']}/fake-llm-1" in dropdown.options or any(
        "fake-llm-1" in o for o in dropdown.options)
    httpx2.delete(f"{stack.api_url()}/connections/{saved['id']}", headers={"Authorization": f"Bearer {reviewer_token}"},
                  timeout=10)
