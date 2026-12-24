"""Images attached to tasks and replies, against the running stack: storage, access, limits and the model's view."""

from __future__ import annotations

import base64
import io
import json
import uuid

import pytest
from PIL import Image
from psycopg.types.json import Jsonb

from athena.samples import SAMPLE_TASK
from tests.support import stack
from tests.support.fake_provider import API_KEY, MODELS, VISION_MODEL, FakeProvider
from tests.support.make_fixture_images import FIXTURE
from tests.support.scenario import FINAL_ANSWER

FIXTURE_B64 = base64.b64encode(FIXTURE.read_bytes()).decode()


def image(data_b64: str = FIXTURE_B64, filename: str = "error_dialog.png") -> dict[str, str]:
    return {"media_type": "image/png", "data_b64": data_b64, "filename": filename}


def unrecorded() -> str:
    return f"image test {uuid.uuid4().hex}"


def guest() -> stack.Api:
    return stack.Api(stack.start_guest())


def username(api: stack.Api) -> str:
    return api.client.get("/me").json()["username"]


def insert_connection(db, owner: str, base_url: str, models: list[str]) -> str:
    connection_id = str(uuid.uuid4())
    db.execute(
        "INSERT INTO provider_connections (id, preset, name, base_url, api_key_encrypted, api_key_hint, status, "
        "models, created_by, owner, verified_at) "
        "VALUES (%s, 'custom', %s, %s, %s, '…6789', 'connected', %s, %s, %s, now())",
        (connection_id, f"Fake {connection_id[:6]}", base_url, stack.encrypt_in_api(API_KEY), Jsonb(models),
         owner, owner),
    )
    return connection_id


@pytest.fixture()
def provider():
    with FakeProvider() as fake:
        yield fake


def test_a_task_image_is_stored_normalized_and_served_only_to_its_owner(running_stack, requester_token, db):
    owner = guest()
    created = owner.client.post("/runs", json={"task": unrecorded(), "images": [image(filename="../../shot<1>.png")]})
    assert created.status_code == 201, created.text
    run_id = created.json()["id"]
    detail = owner.run(run_id)
    [attachment] = detail["attachments"]
    assert (attachment["media_type"], attachment["width"], attachment["height"]) == ("image/png", 480, 160)
    assert attachment["reply_id"] is None and attachment["filename"] == "shot1.png"
    assert "data" not in attachment and "data_b64" not in attachment
    created_event = next(e for e in detail["events"] if e["event"] == "run_created")
    assert created_event["data"]["attachments"][0]["id"] == attachment["id"]
    assert FIXTURE_B64[:200] not in json.dumps(detail)

    url = f"/runs/{run_id}/attachments/{attachment['id']}"
    fetched = owner.client.get(url)
    assert fetched.status_code == 200
    assert fetched.headers["content-type"] == "image/png"
    assert fetched.headers["x-content-type-options"] == "nosniff"
    assert fetched.headers["content-disposition"].startswith("inline")
    assert fetched.headers["cache-control"].startswith("private")
    assert Image.open(io.BytesIO(fetched.content)).size == (480, 160)

    for other in (guest(), stack.Api(requester_token)):
        assert other.client.get(url).status_code == 404
        assert other.client.get(f"/runs/{run_id}").status_code == 404
    assert owner.client.get(f"/runs/{run_id}/attachments/{uuid.uuid4()}").status_code == 404
    elsewhere = owner.client.post("/runs", json={"task": unrecorded()}).json()["id"]
    assert owner.client.get(f"/runs/{elsewhere}/attachments/{attachment['id']}").status_code == 404

    row = db.execute("SELECT owner, sha256, byte_size FROM attachments WHERE id = %s", (attachment["id"],)).fetchone()
    assert row["owner"] == username(owner) and row["byte_size"] == len(fetched.content)


def test_a_repeated_idempotency_key_stores_the_images_once(running_stack, db):
    owner = guest()
    body = {"task": unrecorded(), "images": [image()]}
    key = uuid.uuid4().hex
    first = owner.client.post("/runs", json=body, headers={"Idempotency-Key": key})
    again = owner.client.post("/runs", json=body, headers={"Idempotency-Key": key})
    assert (first.status_code, again.status_code) == (201, 200)
    assert db.execute("SELECT count(*) AS n FROM attachments WHERE run_id = %s",
                      (first.json()["id"],)).fetchone()["n"] == 1


def test_refused_images_create_nothing_and_never_echo_the_data(running_stack):
    owner = guest()
    svg = base64.b64encode(b"<svg xmlns='http://www.w3.org/2000/svg'>" + b"X" * 300 + b"</svg>").decode()
    cases = [
        ([image(svg)], 422, "unsupported_image_type"),
        ([image("not base64!!" * 20)], 422, "invalid_base64"),
        ([image()] * 5, 422, "too_many_images"),
        ([image(FIXTURE_B64[: len(FIXTURE_B64) // 2])], 422, "invalid_image"),
    ]
    for images, status, code in cases:
        response = owner.client.post("/runs", json={"task": unrecorded(), "images": images})
        assert response.status_code == status, response.text
        assert response.json()["detail"]["code"] == code
        assert svg[40:120] not in response.text and FIXTURE_B64[100:200] not in response.text
    schema = owner.client.post("/runs", json={"task": unrecorded(), "images": [{**image(), "extra": FIXTURE_B64}]})
    assert schema.status_code == 422
    assert FIXTURE_B64[100:200] not in schema.text
    assert owner.client.get("/runs").json() == []  # nothing was recorded


def test_oversized_images_and_bodies_are_413(running_stack):
    owner = guest()
    big = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\0" * (5 * 1024 * 1024 + 10)).decode()
    response = owner.client.post("/runs", json={"task": unrecorded(), "images": [image(big)]}, timeout=60)
    assert response.status_code == 413 and response.json()["detail"]["code"] == "image_too_large"
    huge = b'{"task": "x", "images": [{"data_b64": "' + b"A" * (40 * 1024 * 1024) + b'"}]}'
    response = owner.client.post("/runs", content=huge, headers={"Content-Type": "application/json"}, timeout=60)
    assert response.status_code == 413
    assert owner.client.get("/runs").json() == []


def test_models_without_vision_refuse_images(provider, db):
    owner = guest()
    connection_id = insert_connection(db, username(owner), provider.base_url, MODELS)
    ref = f"connection:{connection_id}/fake-llm-1"
    vision = {m["ref"]: m["vision"] for m in owner.client.get("/models").json()["models"]}
    assert vision[ref] is False and vision["openai"] is True
    refused = owner.client.post("/runs", json={"task": SAMPLE_TASK, "model_ref": ref, "images": [image()]})
    assert refused.status_code == 422
    assert refused.json()["detail"]["code"] == "model_does_not_support_images"
    run_id = owner.client.post("/runs", json={"task": SAMPLE_TASK, "model_ref": ref}).json()["id"]
    reply = owner.client.post(f"/runs/{run_id}/messages", json={"message": "see this", "images": [image()]})
    assert reply.status_code == 422 and reply.json()["detail"]["code"] == "model_does_not_support_images"


def _image_parts(request: dict) -> list[dict]:
    return [part for message in request["body"]["messages"] if message["role"] == "user"
            and isinstance(message["content"], list) for part in message["content"] if part["type"] == "image_url"]


def test_the_model_sees_task_and_reply_images_and_checkpoints_hold_only_references(provider, db):
    owner = guest()
    connection_id = insert_connection(db, username(owner), provider.base_url, [*MODELS, VISION_MODEL])
    ref = f"connection:{connection_id}/{VISION_MODEL}"
    created = owner.client.post("/runs", json={"task": SAMPLE_TASK, "model_ref": ref, "images": [image()]})
    assert created.status_code == 201, created.text
    run_id = created.json()["id"]
    paused = owner.wait_for(run_id, {"awaiting_approval", "failed"})
    assert paused["status"] == "awaiting_approval", paused.get("error")
    assert owner.decide(run_id, paused["pending_escalation"]["id"], "approve").status_code == 202
    done = owner.wait_for(run_id, {"completed", "failed"})
    assert (done["status"], done["final_answer"]) == ("completed", FINAL_ANSWER)

    first = next(r for r in provider.chat_requests() if r["body"]["messages"][0]["content"].startswith(
        "ATHENA supervisor agent."))
    [part] = _image_parts(first)
    assert part["image_url"]["url"].startswith("data:image/png;base64,")
    user = next(m for m in first["body"]["messages"] if m["role"] == "user")
    assert [p["type"] for p in user["content"]] == ["image_url", "text"]

    reply = owner.client.post(f"/runs/{run_id}/messages",
                              json={"message": "What does this one say?", "images": [image(filename="second.png")]})
    assert reply.status_code == 202, reply.text
    finished = owner.wait_for(run_id, {"completed", "failed"}, timeout=120)
    assert finished["status"] == "completed", finished.get("error")
    attachments = owner.run(run_id)["attachments"]
    assert [a["reply_id"] for a in attachments] == [None, reply.json()["reply_id"]]
    last = provider.chat_requests()[-1]
    assert len(_image_parts(last)) == 2  # the task's image and the reply's
    added = next(e for e in owner.run(run_id)["events"] if e["event"] == "follow_up_added")
    assert added["data"]["attachments"][0]["filename"] == "second.png"

    for table in ("checkpoint_blobs", "checkpoint_writes"):
        blobs = db.execute(f"SELECT blob FROM {table} WHERE thread_id = %s AND blob IS NOT NULL",
                           (run_id,)).fetchall()
        assert blobs and not any(b"\x89PNG" in bytes(row["blob"]) or b"iVBORw0KGgo" in bytes(row["blob"])
                                 for row in blobs)


@pytest.mark.parametrize("provider_name", ["openai", "anthropic"])
def test_recorded_scenario_runs_with_an_image_on_each_server_provider(running_stack, provider_name):
    """The adapters send the image through the real SDKs; the replay matcher keys on text and tool calls only, so the
    recorded scenario still answers. (The recordings hold no image: re-recording needs live API keys.)"""
    owner = guest()
    created = owner.client.post("/runs", json={"task": SAMPLE_TASK, "provider": provider_name, "images": [image()]})
    assert created.status_code == 201, created.text
    paused = owner.wait_for(created.json()["id"], {"awaiting_approval", "failed"})
    assert paused["status"] == "awaiting_approval", paused.get("error")
    llm_calls = [e["data"] for e in paused["events"] if e["event"] == "llm_call"]
    assert llm_calls and all(call["images"] == 1 for call in llm_calls)


def test_deleting_a_run_deletes_its_images(running_stack, db):
    owner = guest()
    run_id = owner.client.post("/runs", json={"task": unrecorded(), "images": [image(), image()]}).json()["id"]
    owner.wait_for(run_id, {"failed"})
    assert db.execute("SELECT count(*) AS n FROM attachments WHERE run_id = %s", (run_id,)).fetchone()["n"] == 2
    with db.transaction():
        for table in ("audit_log", "task_executions", "tool_executions", "run_messages"):
            db.execute(f"DELETE FROM {table} WHERE run_id = %s", (run_id,))
        db.execute("DELETE FROM runs WHERE id = %s", (run_id,))
    assert db.execute("SELECT count(*) AS n FROM attachments WHERE run_id = %s", (run_id,)).fetchone()["n"] == 0
