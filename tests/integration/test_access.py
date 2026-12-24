"""The access model against the running stack: guests, Google sessions, privacy, daily limits, guest cleanup."""

from __future__ import annotations

import uuid
from typing import Any

import httpx2
import pytest
from joserfc.jwk import RSAKey
from psycopg.types.json import Jsonb

from athena.samples import SAMPLE_TASK
from tests.support import stack
from tests.support.fake_google import CLIENT_ID, FakeGoogle
from tests.support.fake_provider import API_KEY, MODELS, REPLY_PREFIX, FakeProvider
from tests.support.scenario import FINAL_ANSWER


def unrecorded() -> str:
    """A task the replay recordings cannot answer: the run is created, counted, and fails fast."""
    return f"access test {uuid.uuid4().hex}"


def guest() -> stack.Api:
    return stack.Api(stack.start_guest())


def username(api: stack.Api) -> str:
    return api.client.get("/me").json()["username"]


def insert_run(db, created_by: str, status: str, *, shared_model: bool = False) -> str:
    run_id = str(uuid.uuid4())
    db.execute(
        "INSERT INTO runs (id, task, provider, model, status, created_by, max_steps, shared_model) "
        "VALUES (%s, 'inserted by test_access', 'openai', 'gpt', %s, %s, 12, %s)",
        (run_id, status, created_by, shared_model),
    )
    return run_id


def insert_connection(db, owner: str | None, base_url: str, api_key: str = API_KEY) -> str:
    connection_id = str(uuid.uuid4())
    db.execute(
        "INSERT INTO provider_connections (id, preset, name, base_url, api_key_encrypted, api_key_hint, status, "
        "models, created_by, owner, verified_at) "
        "VALUES (%s, 'custom', %s, %s, %s, '…6789', 'connected', %s, %s, %s, now())",
        (connection_id, f"Fake {connection_id[:6]}", base_url, stack.encrypt_in_api(api_key), Jsonb(MODELS),
         owner or "pytest", owner),
    )
    return connection_id


@pytest.fixture()
def provider():
    with FakeProvider() as fake:
        yield fake


def test_a_guest_session_has_a_daily_quota(running_stack):
    me = guest().client.get("/me").json()
    assert me["kind"] == "guest" and me["username"].startswith("guest:")
    assert (me["is_admin"], me["can_review"]) == (False, False)
    assert (me["quota"]["limit"], me["quota"]["used"], me["quota"]["remaining"]) == (5, 0, 5)
    assert me["quota"]["resets_at"].endswith("+00:00")


def test_users_see_and_decide_only_their_own_runs(api, requester_token):
    first, second, requester = guest(), guest(), stack.Api(requester_token)
    runs = {who: client.create_run(unrecorded()) for who, client in
            (("first", first), ("second", second), ("requester", requester))}
    for who, client in (("first", first), ("second", second), ("requester", requester)):
        listed = {r["id"] for r in client.client.get("/runs", params={"limit": 500}).json()}
        assert listed == {runs[who]}
        for other, run_id in runs.items():
            if other == who:
                continue
            assert client.client.get(f"/runs/{run_id}").status_code == 404
            assert client.decide(run_id, "esc_x", "approve").status_code == 404

    everyone = {r["id"] for r in api.client.get("/runs", params={"limit": 500}).json()}
    assert set(runs.values()) <= everyone  # reviewer tokens are admins
    mine = {r["id"] for r in api.client.get("/runs", params={"limit": 500, "mine": "true"}).json()}
    assert not set(runs.values()) & mine

    own = first.create_run(SAMPLE_TASK)
    escalation = first.wait_for(own, {"awaiting_approval"})["pending_escalation"]
    assert first.decide(own, escalation["id"], "reject", "my own run").status_code == 202


def test_private_connections_stay_private(api, provider, db):
    owner, other = guest(), guest()
    connection_id = insert_connection(db, username(owner), provider.base_url)
    ref = f"connection:{connection_id}/fake-llm-1"
    assert [c["id"] for c in owner.client.get("/connections").json()] == [connection_id]
    assert ref in [m["ref"] for m in owner.client.get("/models").json()["models"]]

    assert other.client.get("/connections").json() == []
    assert ref not in [m["ref"] for m in other.client.get("/models").json()["models"]]
    refused = other.client.post("/runs", json={"task": SAMPLE_TASK, "model_ref": ref})
    assert refused.status_code == 422 and "does not exist" in refused.json()["detail"]
    assert other.client.post(f"/connections/{connection_id}/verify").status_code == 404
    assert other.client.delete(f"/connections/{connection_id}").status_code == 404
    assert connection_id not in {c["id"] for c in api.client.get("/connections").json()}  # not even admins
    assert owner.client.delete(f"/connections/{connection_id}").status_code == 204


def test_shared_connections_are_models_for_everyone(api, provider):
    created = api.client.post("/connections", json={"preset": "custom", "name": f"Shared {uuid.uuid4().hex[:6]}",
                                                     "base_url": provider.base_url, "api_key": API_KEY,
                                                     "shared": True}, timeout=60)
    assert created.status_code == 201, created.text
    connection = created.json()
    assert connection["shared"] is True
    visitor = guest()
    options = [m for m in visitor.client.get("/models").json()["models"] if m["connection_id"] == connection["id"]]
    assert options and all(m["shared"] for m in options)
    assert all("api_key_hint" not in m and "base_url" not in m for m in options)
    assert visitor.client.get("/connections").json() == []  # visitors never see the key hint or URL
    assert visitor.client.delete(f"/connections/{connection['id']}").status_code == 404
    assert api.client.delete(f"/connections/{connection['id']}").status_code == 204


def test_guests_cannot_use_custom_urls_or_share(running_stack, provider):
    visitor = guest()
    custom = {"preset": "custom", "base_url": provider.base_url, "api_key": API_KEY}
    assert visitor.client.post("/connections/test", json=custom).status_code == 403
    assert visitor.client.post("/connections", json=custom).status_code == 403
    assert visitor.client.post("/connections", json={"preset": "groq", "api_key": "x", "shared": True}
                               ).status_code == 403
    assert provider.requests == []  # refused before the server called anything


def test_guest_daily_limit_counts_only_shared_models(provider, db):
    visitor = guest()
    for _ in range(5):
        visitor.create_run(unrecorded())
    over = visitor.client.post("/runs", json={"task": unrecorded()})
    assert over.status_code == 429
    assert 0 < int(over.headers["Retry-After"]) <= 86400
    assert "5 free runs" in over.json()["detail"] and "own API key" in over.json()["detail"]
    assert visitor.client.get("/me").json()["quota"]["remaining"] == 0

    connection_id = insert_connection(db, username(visitor), provider.base_url)
    own = visitor.client.post("/runs", json={"task": SAMPLE_TASK, "model_ref": f"connection:{connection_id}/fake-llm-1"})
    assert own.status_code == 201, own.text
    assert own.json()["shared_model"] is False
    run_id = own.json()["id"]
    escalation = visitor.wait_for(run_id, {"awaiting_approval", "failed"})
    assert escalation["status"] == "awaiting_approval", escalation.get("error")
    assert visitor.decide(run_id, escalation["pending_escalation"]["id"], "approve").status_code == 202
    done = visitor.wait_for(run_id, {"completed", "failed"})
    assert (done["status"], done["final_answer"]) == ("completed", FINAL_ANSWER)


def test_signed_in_daily_limit(db):
    user = f"google:test-{uuid.uuid4().hex[:10]}"
    signed_in = stack.Api(stack.insert_session(db, user, "google", email="limit@example.com", email_verified=True))
    for _ in range(19):
        insert_run(db, user, "failed", shared_model=True)
    assert signed_in.client.get("/me").json()["quota"]["remaining"] == 1
    assert signed_in.client.post("/runs", json={"task": unrecorded()}).status_code == 201
    over = signed_in.client.post("/runs", json={"task": unrecorded()})
    assert over.status_code == 429 and "20 free runs" in over.json()["detail"]
    assert "Sign in with Google" not in over.json()["detail"]


def test_google_sign_in_is_off_until_configured(running_stack):
    response = httpx2.post(f"{stack.api_url()}/auth/google", json={"id_token": "x.y.z"}, timeout=15)
    assert response.status_code == 503 and "not configured" in response.json()["detail"]


def _restart_api(env: dict[str, str]) -> None:
    stack.compose("up", "-d", "--wait", "--no-deps", "api", env=env)


def _google(fake: FakeGoogle, token: str) -> httpx2.Response:
    return httpx2.post(f"{stack.api_url()}/auth/google", json={"id_token": token}, timeout=30)


def test_google_sign_in_end_to_end(running_stack):
    other_run = guest().create_run(unrecorded())
    with FakeGoogle() as fake:
        _restart_api({"ATHENA_GOOGLE_CLIENT_ID": CLIENT_ID, "ATHENA_GOOGLE_JWKS_URL": fake.jwks_url,
                      "ATHENA_ADMIN_EMAILS": "Boss@Example.com"})
        try:
            session = _google(fake, fake.sign(sub="2000001", email="visitor@example.com", name="Ada"))
            assert session.status_code == 201, session.text
            visitor = stack.Api(session.json()["token"])
            me = visitor.client.get("/me").json()
            assert (me["kind"], me["username"], me["display_name"], me["is_admin"]) == (
                "google", "google:2000001", "Ada", False)
            assert me["quota"]["limit"] == 20
            assert other_run not in {r["id"] for r in visitor.client.get("/runs").json()}
            assert visitor.client.delete("/auth/session").status_code == 204
            assert visitor.client.get("/me").status_code == 401  # signed out

            expired = _google(fake, fake.sign(iat=1_700_000_000, exp=1_700_000_600))
            assert expired.status_code == 401 and "expired" in expired.json()["detail"]
            assert _google(fake, fake.sign(aud="someone-else")).status_code == 401
            forger = RSAKey.generate_key(2048, parameters={"kid": fake.key.kid})
            assert _google(fake, fake.sign(key=forger)).status_code == 401

            boss = _google(fake, fake.sign(sub="2000002", email="boss@example.com"))
            admin = stack.Api(boss.json()["token"])
            assert admin.client.get("/me").json()["is_admin"] is True
            assert other_run in {r["id"] for r in admin.client.get("/runs", params={"limit": 500}).json()}
            unverified = _google(fake, fake.sign(sub="2000003", email="boss@example.com", email_verified=False))
            assert stack.Api(unverified.json()["token"]).client.get("/me").json()["is_admin"] is False
        finally:
            _restart_api({"ATHENA_GOOGLE_CLIENT_ID": "", "ATHENA_GOOGLE_JWKS_URL": "", "ATHENA_ADMIN_EMAILS": ""})


def _owned(db, user: str, run_ids: list[str]) -> dict[str, Any]:
    def count(sql: str, *params: Any) -> int:
        return db.execute(sql, params or (user,)).fetchone()["n"]

    return {
        "runs": count("SELECT count(*) AS n FROM runs WHERE created_by = %s"),
        "sessions": count("SELECT count(*) AS n FROM user_sessions WHERE username = %s"),
        "preferences": count("SELECT count(*) AS n FROM user_preferences WHERE username = %s"),
        "connections": count("SELECT count(*) AS n FROM provider_connections WHERE owner = %s"),
        "skills": count("SELECT count(*) AS n FROM skills WHERE owner = %s"),
        "agents": count("SELECT count(*) AS n FROM custom_agents WHERE owner = %s"),
        # By run id and by actor: the runs are gone, so a join through them would always count 0.
        "audit": count("SELECT count(*) AS n FROM audit_log WHERE run_id = ANY(%s::uuid[]) OR actor = %s", run_ids,
                       f"user:{user}"),
    }


def test_guest_cleanup_removes_only_guests_who_are_gone(db, provider):
    gone = f"guest:{uuid.uuid4().hex}"
    stack.insert_session(db, gone, "guest", expires_in_hours=-72)
    gone_run = insert_run(db, gone, "completed")
    db.execute("INSERT INTO audit_log (run_id, actor, event) VALUES (%s, %s, 'run_created')", (gone_run, f"user:{gone}"))
    db.execute("INSERT INTO audit_log (actor, event) VALUES (%s, 'guest_session_started')", (f"user:{gone}",))
    db.execute("INSERT INTO user_preferences (username, preferences) VALUES (%s, '{}')", (gone,))
    insert_connection(db, gone, provider.base_url)
    db.execute("INSERT INTO skills (id, owner, name, description, instructions, source) "
               "VALUES (%s, %s, 'gone-skill', 'd', 'i', 'upload')", (str(uuid.uuid4()), gone))
    db.execute("INSERT INTO custom_agents (id, owner, name, instructions) VALUES (%s, %s, 'Gone agent', 'i')",
               (str(uuid.uuid4()), gone))

    busy = f"guest:{uuid.uuid4().hex}"
    stack.insert_session(db, busy, "guest", expires_in_hours=-72)
    busy_run = insert_run(db, busy, "running")

    current = guest()
    current_run = current.create_run(unrecorded())
    try:
        output = stack.compose("exec", "-T", "worker", "python", "-m", "athena.cli", "purge-guests")
        assert "purged" in output
        assert _owned(db, gone, [gone_run]) == {"runs": 0, "sessions": 0, "preferences": 0, "connections": 0,
                                                "skills": 0, "agents": 0, "audit": 0}
        assert db.execute("SELECT count(*) AS n FROM runs WHERE id = %s", (busy_run,)).fetchone()["n"] == 1
        assert _owned(db, busy, [busy_run])["sessions"] == 1
        assert current.run(current_run)["id"] == current_run  # a current guest keeps everything
    finally:
        db.execute("UPDATE runs SET status = 'failed', error = 'test cleanup' WHERE id = %s", (busy_run,))


def test_limited_users_cannot_extend_a_shared_model_run(api, db):
    """The daily limit counts runs, so approving a step-limit escalation would buy free LLM calls on a shared model."""
    visitor = guest()
    run_id = insert_run(db, username(visitor), "awaiting_approval", shared_model=True)
    escalation = {"id": f"esc_{uuid.uuid4().hex[:8]}", "kind": "step_limit", "agent": "supervisor",
                  "reason": "step budget used", "tool_calls": []}
    db.execute("UPDATE runs SET pending_escalation = %s WHERE id = %s", (Jsonb(escalation), run_id))
    try:
        refused = visitor.decide(run_id, escalation["id"], "approve")
        assert refused.status_code == 403 and "admin" in refused.json()["detail"]
        assert stack.Api(api.token).run(run_id)["status"] == "awaiting_approval"  # nothing was recorded
    finally:
        db.execute("UPDATE runs SET status = 'failed', error = 'test cleanup' WHERE id = %s", (run_id,))


def test_a_reply_continues_a_finished_run(api, provider, db):
    visitor = guest()
    connection_id = insert_connection(db, username(visitor), provider.base_url)
    created = visitor.client.post("/runs", json={"task": SAMPLE_TASK,
                                                 "model_ref": f"connection:{connection_id}/fake-llm-1"})
    run_id = created.json()["id"]
    paused = visitor.wait_for(run_id, {"awaiting_approval", "failed"})
    assert visitor.decide(run_id, paused["pending_escalation"]["id"], "approve").status_code == 202
    assert visitor.wait_for(run_id, {"completed", "failed"})["final_answer"] == FINAL_ANSWER

    assert guest().client.post(f"/runs/{run_id}/messages", json={"message": "hi"}).status_code == 404
    assert api.client.post(f"/runs/{run_id}/messages", json={"message": "hi"}).status_code == 403  # admin, not owner
    assert visitor.client.post(f"/runs/{run_id}/messages", json={"message": ""}).status_code == 422

    sent = visitor.client.post(f"/runs/{run_id}/messages", json={"message": "Who owns the ticket?"})
    assert sent.status_code == 202, sent.text
    assert visitor.client.post(f"/runs/{run_id}/messages", json={"message": "again"}).status_code == 409
    done = visitor.wait_for(run_id, {"completed", "failed"})
    assert done["status"] == "completed", done.get("error")
    assert done["final_answer"] == f"{REPLY_PREFIX}Who owns the ticket?"
    events = [e["event"] for e in done["events"]]
    assert events.count("run_completed") >= 2 and "follow_up_added" in events and "follow_up_started" in events
    assert stack.count_rows(db, "tickets", run_id) == 1  # the earlier actions did not run again
    applied = db.execute("SELECT applied_at FROM run_messages WHERE run_id = %s", (run_id,)).fetchone()
    assert applied["applied_at"] is not None


def test_replies_on_shared_models_count_against_the_daily_limit(db):
    visitor = guest()
    user = username(visitor)
    for _ in range(4):
        insert_run(db, user, "failed", shared_model=True)
    finished = insert_run(db, user, "completed", shared_model=True)
    assert visitor.client.get("/me").json()["quota"]["remaining"] == 0
    over = visitor.client.post(f"/runs/{finished}/messages", json={"message": "one more"})
    assert over.status_code == 429 and "Retry-After" in over.headers
    db.execute("DELETE FROM runs WHERE created_by = %s AND status = 'failed' AND id <> %s", (user, finished))
    assert visitor.client.post(f"/runs/{finished}/messages", json={"message": "one more"}).status_code == 202
    assert visitor.client.get("/me").json()["quota"]["used"] == 2  # the run and its reply
