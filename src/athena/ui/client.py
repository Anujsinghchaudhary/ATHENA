"""The console's only way into ATHENA: the HTTP API, authenticated with the user's session or access token."""

from __future__ import annotations

import os
from typing import Any

import httpx2

DEFAULT_API_URL = "http://localhost:8000"


def api_url() -> str:
    """Read at call time, so the setting is never frozen at import."""
    return os.environ.get("ATHENA_API_URL", DEFAULT_API_URL)


class ApiError(Exception):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(f"HTTP {status}: {detail}")
        self.status = status
        self.detail = detail


class ApiUnavailable(ApiError):
    def __init__(self, detail: str) -> None:
        super().__init__(0, detail)


def _detail(response: httpx2.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return response.text[:500]
    detail = body.get("detail", body) if isinstance(body, dict) else body
    if isinstance(detail, dict) and isinstance(detail.get("message"), str):  # coded errors: {"code", "message"}
        return detail["message"][:500]
    if isinstance(detail, list):  # FastAPI validation errors: keep the messages, drop the echoed input
        return "; ".join(str(item.get("msg", item)) for item in detail if isinstance(item, dict)) or "invalid request"
    return str(detail)[:500]


def _upload_timeout(images: list[dict[str, str]] | None) -> dict[str, Any]:
    """A longer timeout for requests that carry images; otherwise the client's default (no keyword)."""
    return {"timeout": 60} if images else {}


class AthenaApi:
    def __init__(self, token: str | None, base_url: str | None = None, timeout: float = 15) -> None:
        """``token`` None: only the sign-in endpoints (/auth/guest, /auth/google) work."""
        self.base_url = base_url or api_url()
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        self._client = httpx2.Client(base_url=self.base_url, headers=headers, timeout=timeout)

    def __enter__(self) -> AthenaApi:
        return self

    def __exit__(self, *exc: object) -> None:
        self._client.close()

    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        response = self._send(method, path, **kwargs)
        if response.status_code == 204:
            return None
        return response.json()

    def _send(self, method: str, path: str, **kwargs: Any) -> httpx2.Response:
        try:
            response = self._client.request(method, path, **kwargs)
        except httpx2.HTTPError as exc:
            raise ApiUnavailable(f"cannot reach the ATHENA API at {self.base_url} ({type(exc).__name__})") from exc
        if response.status_code >= 400:
            raise ApiError(response.status_code, _detail(response))
        return response

    # Sessions ---------------------------------------------------------------------------------------------
    def start_guest(self) -> dict[str, Any]:
        return self._request("POST", "/auth/guest")

    def sign_in_google(self, id_token: str) -> dict[str, Any]:
        return self._request("POST", "/auth/google", json={"id_token": id_token})

    def end_session(self) -> None:
        self._request("DELETE", "/auth/session")

    def me(self) -> dict[str, Any]:
        return self._request("GET", "/me")

    def config(self) -> dict[str, Any]:
        return self._request("GET", "/config")

    def save_preferences(self, preferences: dict[str, Any]) -> dict[str, Any]:
        return self._request("PUT", "/me/preferences", json=preferences)

    def runs(self, limit: int = 500, mine: bool = False) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"limit": limit}
        if mine:
            params["mine"] = "true"
        return self._request("GET", "/runs", params=params)

    def run(self, run_id: str) -> dict[str, Any]:
        return self._request("GET", f"/runs/{run_id}")

    def create_run(
        self, task: str, *, model_ref: str | None, max_steps: int | None, idempotency_key: str,
        reasoning_effort: str | None = None, agent_id: str | None = None, skill_ids: list[str] | None = None,
        images: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"task": task}
        if images:
            body["images"] = list(images)
        if model_ref:
            body["model_ref"] = model_ref
        if reasoning_effort:
            body["reasoning_effort"] = reasoning_effort
        if max_steps:
            body["max_steps"] = max_steps
        if agent_id:
            body["agent_id"] = agent_id
        if skill_ids:
            body["skill_ids"] = list(skill_ids)
        # Images make the request larger and the API decodes them: allow more time than the default.
        return self._request("POST", "/runs", json=body, headers={"Idempotency-Key": idempotency_key},
                             **_upload_timeout(images))

    def attachment(self, run_id: str, attachment_id: str) -> bytes:
        """An attached image's bytes (PNG or JPEG, normalized by the API)."""
        return self._send("GET", f"/runs/{run_id}/attachments/{attachment_id}", timeout=30).content

    # Skills and custom agents -----------------------------------------------------------------------------
    def skills(self) -> list[dict[str, Any]]:
        return self._request("GET", "/skills")

    def skill(self, skill_id: str) -> dict[str, Any]:
        return self._request("GET", f"/skills/{skill_id}")

    def upload_skill(self, content: str) -> dict[str, Any]:
        return self._request("POST", "/skills", json={"content": content})

    def install_skill(self, url: str) -> dict[str, Any]:
        return self._request("POST", "/skills/github", json={"url": url}, timeout=40)

    def delete_skill(self, skill_id: str) -> None:
        self._request("DELETE", f"/skills/{skill_id}")

    def agents(self) -> list[dict[str, Any]]:
        return self._request("GET", "/agents")

    def save_agent(self, fields: dict[str, Any], agent_id: str | None = None) -> dict[str, Any]:
        """Create the agent, or update it when ``agent_id`` is given."""
        if agent_id:
            return self._request("PUT", f"/agents/{agent_id}", json=fields)
        return self._request("POST", "/agents", json=fields)

    def delete_agent(self, agent_id: str) -> None:
        self._request("DELETE", f"/agents/{agent_id}")

    # Models and provider connections ----------------------------------------------------------------------
    def models(self) -> dict[str, Any]:
        return self._request("GET", "/models")

    def providers(self) -> list[dict[str, Any]]:
        return self._request("GET", "/providers")

    def connections(self) -> list[dict[str, Any]]:
        return self._request("GET", "/connections")

    def test_connection(self, preset: str, base_url: str, api_key: str) -> dict[str, Any]:
        return self._request("POST", "/connections/test",
                             json={"preset": preset, "base_url": base_url, "api_key": api_key}, timeout=40)

    def create_connection(
        self, preset: str, name: str, base_url: str, api_key: str, shared: bool = False
    ) -> dict[str, Any]:
        return self._request("POST", "/connections",
                             json={"preset": preset, "name": name, "base_url": base_url, "api_key": api_key,
                                   "shared": shared},
                             timeout=40)

    def verify_connection(self, connection_id: str) -> dict[str, Any]:
        return self._request("POST", f"/connections/{connection_id}/verify", timeout=40)

    def delete_connection(self, connection_id: str) -> None:
        self._request("DELETE", f"/connections/{connection_id}")

    def reply(self, run_id: str, message: str, images: list[dict[str, str]] | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {"message": message}
        if images:
            body["images"] = list(images)
        return self._request("POST", f"/runs/{run_id}/messages", json=body, **_upload_timeout(images))

    def decide(self, run_id: str, escalation_id: str, decision: str, comment: str) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/runs/{run_id}/decision",
            json={"escalation_id": escalation_id, "decision": decision, "comment": comment},
        )
