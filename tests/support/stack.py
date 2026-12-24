"""Helpers for tests that drive the Docker Compose stack started with ``docker compose up``."""

from __future__ import annotations

import os
import secrets
import subprocess
import time
from collections.abc import Callable
from typing import Any

import httpx2
import psycopg
from psycopg.rows import dict_row

from tests.support.paths import REPO_ROOT


def dotenv() -> dict[str, str]:
    """Values from .env, which Docker Compose also reads, so tests see the same ports and password."""
    path = REPO_ROOT / ".env"
    values: dict[str, str] = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, _, value = line.partition("=")
                values[key.strip()] = value.strip().strip("'\"")
    return values


def setting(name: str, default: str) -> str:
    return os.environ.get(name) or dotenv().get(name) or default


def api_url() -> str:
    return os.environ.get("ATHENA_TEST_API_URL") or f"http://127.0.0.1:{setting('ATHENA_API_PORT', '8000')}"


def jaeger_url() -> str:
    return f"http://127.0.0.1:{setting('ATHENA_JAEGER_PORT', '16686')}"


def database_url() -> str:
    password = setting("POSTGRES_PASSWORD", "athena-local-dev")
    return f"postgresql://athena:{password}@127.0.0.1:{setting('ATHENA_PG_PORT', '55432')}/athena"


def compose(*args: str, env: dict[str, str] | None = None, timeout: float = 600) -> str:
    result = subprocess.run(
        ["docker", "compose", *args],
        cwd=REPO_ROOT,
        env={**os.environ, **(env or {})},
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    if result.returncode != 0:
        raise RuntimeError(f"docker compose {' '.join(args)} failed ({result.returncode}):\n{result.stderr[-4000:]}")
    return result.stdout


def wait_until(predicate: Callable[[], Any], timeout: float, interval: float = 0.5, what: str = "condition") -> Any:
    deadline = time.monotonic() + timeout
    last: Any = None
    while time.monotonic() < deadline:
        try:
            last = predicate()
        except (httpx2.HTTPError, psycopg.OperationalError):
            last = None
        if last:
            return last
        time.sleep(interval)
    raise AssertionError(f"timed out after {timeout:.0f}s waiting for {what}")


def create_token(username: str, role: str) -> str:
    output = compose("exec", "-T", "api", "python", "-m", "athena.cli", "create-token", "--username", username,
                     "--role", role)
    return output.strip().splitlines()[-1].strip()


def start_guest() -> str:
    """A guest session token, as the console gets one for a new visitor."""
    response = httpx2.post(f"{api_url()}/auth/guest", timeout=15)
    assert response.status_code == 201, response.text
    return response.json()["token"]


def insert_session(db: psycopg.Connection[Any], username: str, kind: str, *, email: str | None = None,
                   email_verified: bool = False, expires_in_hours: float = 1) -> str:
    """A console session written straight to the database (negative hours: already expired)."""
    from athena.repository import Repository

    token = secrets.token_urlsafe(32)
    db.execute(
        "INSERT INTO user_sessions (token_hash, username, kind, email, email_verified, display_name, created_at, "
        "expires_at) VALUES (%s, %s, %s, %s, %s, '', now() - interval '1 day', now() + make_interval(secs => %s))",
        (Repository.hash_token(token), username, kind, email, email_verified, expires_in_hours * 3600),
    )
    return token


def encrypt_in_api(plaintext: str) -> str:
    """Encrypt with the stack's own key (only the API and worker containers hold it)."""
    return compose(
        "exec", "-T", "api", "python", "-c",
        f"from athena.config import get_settings; from athena.connections.secrets import encrypt; "
        f"print(encrypt(get_settings(), {plaintext!r}))",
    ).strip().splitlines()[-1]


class Api:
    def __init__(self, token: str) -> None:
        self.token = token
        self.client = httpx2.Client(base_url=api_url(), headers={"Authorization": f"Bearer {token}"}, timeout=15)

    def create_run(self, task: str, provider: str | None = None, idempotency_key: str | None = None) -> str:
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else {}
        body: dict[str, Any] = {"task": task}
        if provider:
            body["provider"] = provider
        response = self.client.post("/runs", json=body, headers=headers)
        assert response.status_code in (200, 201), response.text
        return response.json()["id"]

    def run(self, run_id: str) -> dict[str, Any]:
        response = self.client.get(f"/runs/{run_id}")
        response.raise_for_status()
        return response.json()

    def wait_for(self, run_id: str, statuses: set[str], timeout: float = 120) -> dict[str, Any]:
        return wait_until(
            lambda: (detail := self.run(run_id))["status"] in statuses and detail,
            timeout,
            what=f"run {run_id} to reach {sorted(statuses)}",
        )

    def decide(self, run_id: str, escalation_id: str, decision: str, comment: str = "") -> httpx2.Response:
        return self.client.post(
            f"/runs/{run_id}/decision", json={"escalation_id": escalation_id, "decision": decision, "comment": comment}
        )


def db_connect() -> psycopg.Connection[dict[str, Any]]:
    return psycopg.connect(database_url(), autocommit=True, row_factory=dict_row)


def ledger(conn: psycopg.Connection[Any], run_id: str) -> dict[str, dict[str, Any]]:
    rows = conn.execute(
        "SELECT tool_name, tool_call_id, status, executions, replays FROM tool_executions WHERE run_id = %s", (run_id,)
    ).fetchall()
    return {row["tool_name"]: row for row in rows}


def count_rows(conn: psycopg.Connection[Any], table: str, run_id: str) -> int:
    assert table in {"tickets", "notifications"}
    return conn.execute(f"SELECT count(*) AS n FROM {table} WHERE run_id = %s", (run_id,)).fetchone()["n"]


def events(conn: psycopg.Connection[Any], run_id: str) -> list[dict[str, Any]]:
    return conn.execute(
        "SELECT actor, event, data FROM audit_log WHERE run_id = %s ORDER BY id", (run_id,)
    ).fetchall()


def checkpoints(conn: psycopg.Connection[Any], run_id: str) -> list[dict[str, Any]]:
    """LangGraph checkpoints of a run in creation order (checkpoint ids are time-ordered UUIDs)."""
    return conn.execute(
        "SELECT checkpoint_id, parent_checkpoint_id, (metadata->>'step')::int AS step FROM checkpoints "
        "WHERE thread_id = %s AND checkpoint_ns = '' ORDER BY checkpoint_id",
        (run_id,),
    ).fetchall()
