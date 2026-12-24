"""Saved provider connections. API keys are stored encrypted and never returned."""

from __future__ import annotations

import uuid
from typing import Any

from psycopg import errors
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from athena.config import Settings
from athena.connections import secrets
from athena.connections.catalog import BY_KEY
from athena.connections.probe import ProbeResult

_PUBLIC = ("id, preset, name, base_url, api_key_hint, status, status_detail, models, created_by, owner, "
           "verified_at, created_at, updated_at")


class DuplicateName(Exception):
    """The owner already has a connection with this name (names are compared ignoring case)."""


def public_view(row: dict[str, Any]) -> dict[str, Any]:
    preset = BY_KEY.get(row["preset"])
    return {
        "id": str(row["id"]),
        "preset": row["preset"],
        "label": preset.label if preset else row["preset"],
        "family": preset.family if preset else None,
        "name": row["name"],
        "base_url": row["base_url"],
        "api_key_hint": row["api_key_hint"],
        "status": row["status"],
        "status_detail": row["status_detail"],
        "models": list(row["models"] or []),
        "runnable": bool(preset and preset.runnable),
        "created_by": row["created_by"],
        "shared": row["owner"] is None,
        "verified_at": row["verified_at"].isoformat() if row["verified_at"] else None,
        "updated_at": row["updated_at"].isoformat(),
    }


class ConnectionStore:
    def __init__(self, pool: ConnectionPool, settings: Settings) -> None:
        self.pool = pool
        self.settings = settings

    def _select(self, where: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
        with self.pool.connection() as conn:
            rows = conn.execute(
                f"SELECT {_PUBLIC} FROM provider_connections WHERE {where} ORDER BY created_at", params
            ).fetchall()
        return [public_view(row) for row in rows]

    def list_visible(self, username: str, include_shared: bool) -> list[dict[str, Any]]:
        """The settings list: the user's own connections, plus the shared ones for admins."""
        return self._select("owner = %s OR (%s AND owner IS NULL)", (username, include_shared))

    def list_runnable(self, username: str) -> list[dict[str, Any]]:
        """Connections the user may run on: their own and the shared ones."""
        return self._select("owner = %s OR owner IS NULL", (username,))

    def get(self, connection_id: str) -> dict[str, Any] | None:
        found = self._select("id = %s", (connection_id,))
        return found[0] if found else None

    def get_usable(self, connection_id: str, username: str) -> dict[str, Any] | None:
        """The connection when the user may run on it (own or shared), else None."""
        found = self._select("id = %s AND (owner = %s OR owner IS NULL)", (connection_id, username))
        return found[0] if found else None

    def get_manageable(self, connection_id: str, username: str, is_admin: bool) -> dict[str, Any] | None:
        """The connection when the user may verify or remove it (own, or shared for admins), else None."""
        found = self._select("id = %s AND (owner = %s OR (%s AND owner IS NULL))",
                             (connection_id, username, is_admin))
        return found[0] if found else None

    def credentials(self, connection_id: str) -> tuple[dict[str, Any], str] | None:
        """(public view, decrypted API key) for building a provider. Only the worker and verify call this."""
        with self.pool.connection() as conn:
            row = conn.execute(f"SELECT {_PUBLIC}, api_key_encrypted FROM provider_connections WHERE id = %s",
                               (connection_id,)).fetchone()
        if row is None:
            return None
        api_key = secrets.decrypt(self.settings, row["api_key_encrypted"]) if row["api_key_encrypted"] else ""
        return public_view(row), api_key

    def create(self, *, preset: str, name: str, base_url: str, api_key: str, created_by: str,
               result: ProbeResult, owner: str | None) -> dict[str, Any]:
        """Save a connection. ``owner`` None shares it with everyone; otherwise only the owner sees it."""
        encrypted = secrets.encrypt(self.settings, api_key) if api_key else None
        try:
            with self.pool.connection() as conn:
                row = conn.execute(
                    f"""
                    INSERT INTO provider_connections (id, preset, name, base_url, api_key_encrypted, api_key_hint,
                        status, status_detail, models, created_by, owner, verified_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now())
                    RETURNING {_PUBLIC}
                    """,
                    (str(uuid.uuid4()), preset, name, base_url, encrypted, secrets.hint(api_key) if api_key else "",
                     "connected" if result.ok else "failed", result.message, Jsonb(result.models), created_by, owner),
                ).fetchone()
        except errors.UniqueViolation as exc:
            raise DuplicateName(name) from exc
        return public_view(row)

    def record_verification(self, connection_id: str, result: ProbeResult) -> dict[str, Any] | None:
        with self.pool.connection() as conn:
            row = conn.execute(
                f"""
                UPDATE provider_connections
                SET status = %s, status_detail = %s, models = CASE WHEN %s THEN %s ELSE models END,
                    verified_at = now(), updated_at = now()
                WHERE id = %s
                RETURNING {_PUBLIC}
                """,
                ("connected" if result.ok else "failed", result.message, result.ok, Jsonb(result.models),
                 connection_id),
            ).fetchone()
        return public_view(row) if row else None

    def delete(self, connection_id: str) -> str:
        """Returns 'deleted', 'missing', or 'in_use' (runs reference it; their history keeps the reference)."""
        with self.pool.connection() as conn, conn.transaction():
            used = conn.execute(
                "SELECT count(*) AS n FROM runs WHERE connection_id = %s AND status IN ('queued', 'running', "
                "'awaiting_approval')",
                (connection_id,),
            ).fetchone()["n"]
            if used:
                return "in_use"
            conn.execute("UPDATE runs SET connection_id = NULL WHERE connection_id = %s", (connection_id,))
            deleted = conn.execute("DELETE FROM provider_connections WHERE id = %s", (connection_id,)).rowcount
        return "deleted" if deleted else "missing"
