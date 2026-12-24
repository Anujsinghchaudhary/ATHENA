"""Attaching images in the console: what a submission sends, the client calls, and thumbnails on the run page."""

from __future__ import annotations

import base64
import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx2
import pytest
from streamlit.testing.v1 import AppTest

from athena.ui import attachments, session
from athena.ui.attachments import DEFAULT_TEXT, Upload, build_submission
from athena.ui.client import ApiError, AthenaApi
from tests.support.make_fixture_images import FIXTURE

PNG = FIXTURE.read_bytes()
LIMITS = {"max_images": 4, "max_bytes": 5 * 1024 * 1024}


def upload(name: str = "shot.png", data: bytes = PNG) -> Upload:
    return Upload(name=name, data=data)


# build_submission ----------------------------------------------------------------------------------------
def test_text_only():
    submission = build_submission("  Checkout is down  ", [], vision=True, **LIMITS)
    assert (submission.text, submission.images, submission.error) == ("Checkout is down", [], None)
    assert submission.ready


def test_nothing_to_send():
    submission = build_submission("   ", [], vision=True, **LIMITS)
    assert not submission.ready and submission.error is None


def test_files_only_use_the_default_text():
    submission = build_submission("", [upload()], vision=True, **LIMITS)
    assert submission.text == DEFAULT_TEXT == "Please analyse the attached image(s)."
    assert submission.images == [{"media_type": "image/png", "data_b64": base64.b64encode(PNG).decode(),
                                  "filename": "shot.png"}]
    assert submission.ready


def test_text_and_files():
    submission = build_submission("What failed?", [upload("a.jpg"), upload("../b.webp")], vision=True, **LIMITS)
    assert submission.text == "What failed?"
    assert [(i["media_type"], i["filename"]) for i in submission.images] == [("image/jpeg", "a.jpg"),
                                                                             ("image/webp", "b.webp")]


def test_files_on_a_model_without_vision_are_refused():
    submission = build_submission("look", [upload()], vision=False, **LIMITS)
    assert not submission.ready and "cannot view images" in submission.error


def test_too_many_files_are_refused():
    submission = build_submission("x", [upload()] * 5, vision=True, **LIMITS)
    assert not submission.ready and "at most 4 images" in submission.error


def test_oversized_files_are_refused_by_name():
    submission = build_submission("x", [upload("huge<1>.png", b"\0" * 2000)], vision=True, max_images=4,
                                  max_bytes=1000)
    assert not submission.ready and "huge1.png" in submission.error and "<" not in submission.error


def test_empty_files_are_refused():
    submission = build_submission("x", [upload("empty.png", b"")], vision=True, **LIMITS)
    assert not submission.ready and "empty.png" in submission.error


def test_chat_input_values_are_read_from_strings_and_objects():
    class File:
        name = "shot.png"

        def getvalue(self) -> bytes:
            return PNG

    class Value:
        text = " hi "
        files = [File()]

    assert attachments.read_chat_value("plain") == ("plain", [])
    text, files = attachments.read_chat_value(Value())
    assert text == " hi " and files == [Upload(name="shot.png", data=PNG)]
    assert attachments.read_chat_value(None) == ("", [])


def test_accepted_types_and_upload_size():
    assert attachments.FILE_TYPES == ["png", "jpg", "jpeg", "webp", "gif"]
    assert attachments.upload_size_mb(5 * 1024 * 1024) == 5
    assert attachments.upload_size_mb(5 * 1024 * 1024 + 1) == 6


# Client --------------------------------------------------------------------------------------------------
def _client(handler) -> AthenaApi:
    api = AthenaApi("token", base_url="http://athena.test")
    api._client = httpx2.Client(base_url="http://athena.test", transport=httpx2.MockTransport(handler))
    return api


def test_client_sends_images_with_runs_and_replies():
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(201, json={"id": "run-1", "run_id": "run-1", "reply_id": 3, "status": "queued"})

    images = [{"media_type": "image/png", "data_b64": "AAAA", "filename": "a.png"}]
    api = _client(handler)
    api.create_run("task", model_ref="openai", max_steps=None, idempotency_key="k", images=images)
    api.reply("run-1", "and this", images=images)
    api.create_run("task", model_ref="openai", max_steps=None, idempotency_key="k2")
    bodies = [json.loads(r.content) for r in seen]
    assert bodies[0]["images"] == images and bodies[1] == {"message": "and this", "images": images}
    assert "images" not in bodies[2]


def test_client_fetches_attachment_bytes_and_reads_coded_errors():
    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/runs/run-1/attachments/a1":
            return httpx2.Response(200, content=PNG, headers={"content-type": "image/png"})
        return httpx2.Response(422, json={"detail": {"code": "model_does_not_support_images",
                                                     "message": "gpt-3.5 cannot view images"}})

    api = _client(handler)
    assert api.attachment("run-1", "a1") == PNG
    with pytest.raises(ApiError) as info:
        api.reply("run-1", "x", images=[{"data_b64": "AAAA"}])
    assert info.value.detail == "gpt-3.5 cannot view images"


# Run page ------------------------------------------------------------------------------------------------
RUN_PAGE = Path(__file__).resolve().parents[2] / "src" / "athena" / "ui" / "views" / "run.py"
NOW = "2026-12-24T10:00:00+00:00"
ATTACHMENT = {"id": "att-1", "reply_id": None, "media_type": "image/png", "filename": "dialog<script>.png",
              "width": 480, "height": 160, "byte_size": len(PNG), "sha256": "x"}


class FakeApi:
    def __init__(self, detail: dict[str, Any]) -> None:
        self.detail = detail
        self.fetched: list[tuple[str, str]] = []

    @contextmanager
    def __call__(self) -> Iterator[FakeApi]:
        yield self

    def runs(self, **_: Any) -> list[dict[str, Any]]:
        return []

    def run(self, _run_id: str) -> dict[str, Any]:
        return self.detail

    def attachment(self, run_id: str, attachment_id: str) -> bytes:
        self.fetched.append((run_id, attachment_id))
        return PNG


def run_detail(**extra: Any) -> dict[str, Any]:
    return {
        "id": "run-1", "task": "What does the screenshot say?", "status": "completed", "created_by": "alice",
        "created_at": NOW, "provider": "openai", "model": "gpt-6.2-sol", "step_count": 1, "max_steps": 12,
        "tool_executions": [], "pending_escalation": None, "final_answer": "It says ERROR 503.",
        "events": [{"id": 1, "ts": NOW, "actor": "worker", "event": "run_completed", "data": {}}],
        **extra,
    }


def open_run(monkeypatch: pytest.MonkeyPatch, detail: dict[str, Any]) -> tuple[AppTest, FakeApi]:
    fake = FakeApi(detail)
    monkeypatch.setattr(session, "api", fake)
    at = AppTest.from_file(str(RUN_PAGE), default_timeout=30)
    at.session_state["athena_token"] = "token"
    at.session_state["athena_user"] = {"username": f"alice-{id(fake)}", "kind": "token", "role": "requester",
                                       "is_admin": False, "preferences": {"refresh_seconds": 0}}
    detail["created_by"] = at.session_state["athena_user"]["username"]
    at.query_params["id"] = "run-1"
    at.run()
    assert not at.exception, at.exception
    return at, fake


def test_task_images_show_as_thumbnails_with_plain_text_names(monkeypatch):
    at, fake = open_run(monkeypatch, run_detail(attachments=[ATTACHMENT],
                                                image_input={"vision": True, "max_per_message": 4,
                                                             "max_bytes": 5242880}))
    assert fake.fetched == [("run-1", "att-1")]
    assert len(at.get("image")) == 1
    assert "dialogscript.png" in [t.value for t in at.text]
    assert not any("<script" in m.value for m in at.markdown)
    assert any("sent to the model's provider" in c.value for c in at.caption)


def test_reply_bar_accepts_images_only_on_a_model_with_vision(monkeypatch):
    def accepts(at: AppTest) -> bool:
        return bool(at.chat_input(key="reply").proto.accept_file)

    vision_at, _ = open_run(monkeypatch, run_detail(image_input={"vision": True, "max_per_message": 4,
                                                                 "max_bytes": 5242880}))
    assert accepts(vision_at)
    blind_at, _ = open_run(monkeypatch, run_detail(image_input={"vision": False, "max_per_message": 4,
                                                                "max_bytes": 5242880}))
    assert not accepts(blind_at)
    assert any("cannot view images" in c.value for c in blind_at.caption)
