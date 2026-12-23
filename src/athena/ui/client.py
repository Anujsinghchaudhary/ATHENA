"""The console's only way into ATHENA: the HTTP API, authenticated with the user's bearer token."""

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
    if isinstance(detail, list):  # FastAPI validation errors: keep the messages, drop the echoed input
        return "; ".join(str(item.get("msg", item)) for item in detail if isinstance(item, dict)) or "invalid request"
    return str(detail)[:500]


class AthenaApi:
    def __init__(self, token: str, base_url: str | None = None, timeout: float = 15) -> None:
        self.base_url = base_url or api_url()
        self._client = httpx2.Client(
            base_url=self.base_url, headers={"Authorization": f"Bearer {token}"}, timeout=timeout
        )

    def __enter__(self) -> AthenaApi:
        return self

    def __exit__(self, *exc: object) -> None:
        self._client.close()

    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        try:
            response = self._client.request(method, path, **kwargs)
        except httpx2.HTTPError as exc:
            raise ApiUnavailable(f"cannot reach the ATHENA API at {self.base_url} ({type(exc).__name__})") from exc
        if response.status_code >= 400:
            raise ApiError(response.status_code, _detail(response))
        return response.json()

    def me(self) -> dict[str, Any]:
        return self._request("GET", "/me")

    def config(self) -> dict[str, Any]:
        return self._request("GET", "/config")

    def save_preferences(self, preferences: dict[str, Any]) -> dict[str, Any]:
        return self._request("PUT", "/me/preferences", json=preferences)

    def runs(self, limit: int = 500) -> list[dict[str, Any]]:
        return self._request("GET", "/runs", params={"limit": limit})

    def run(self, run_id: str) -> dict[str, Any]:
        return self._request("GET", f"/runs/{run_id}")

    def create_run(
        self, task: str, *, model_ref: str | None, max_steps: int | None, idempotency_key: str
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"task": task}
        if model_ref:
            body["model_ref"] = model_ref
        if max_steps:
            body["max_steps"] = max_steps
        return self._request("POST", "/runs", json=body, headers={"Idempotency-Key": idempotency_key})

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

    def create_connection(self, preset: str, name: str, base_url: str, api_key: str) -> dict[str, Any]:
        return self._request("POST", "/connections",
                             json={"preset": preset, "name": name, "base_url": base_url, "api_key": api_key},
                             timeout=40)

    def verify_connection(self, connection_id: str) -> dict[str, Any]:
        return self._request("POST", f"/connections/{connection_id}/verify", timeout=40)

    def delete_connection(self, connection_id: str) -> None:
        try:
            response = self._client.delete(f"/connections/{connection_id}")
        except httpx2.HTTPError as exc:
            raise ApiUnavailable(f"cannot reach the ATHENA API at {self.base_url} ({type(exc).__name__})") from exc
        if response.status_code >= 400:
            raise ApiError(response.status_code, _detail(response))

    def decide(self, run_id: str, escalation_id: str, decision: str, comment: str) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/runs/{run_id}/decision",
            json={"escalation_id": escalation_id, "decision": decision, "comment": comment},
        )
