"""SQL for runs, decisions, task idempotency keys, audit events and API tokens. All queries are parameterized."""

from __future__ import annotations

import hashlib
import secrets
import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from athena.images import NormalizedImage
from athena.tracing import current_trace_id

TERMINAL_STATUSES = frozenset({"completed", "rejected", "failed"})
RUN_STATUSES = ("queued", "running", "awaiting_approval", "completed", "rejected", "failed")


class DecisionConflict(Exception):
    """The decision does not apply: wrong run state, stale escalation id, or already decided."""


class QuotaExceeded(Exception):
    """The user has used today's runs on shared models."""

    def __init__(self, limit: int, used: int) -> None:
        super().__init__(f"daily limit of {limit} runs on shared models reached ({used} used)")
        self.limit = limit
        self.used = used


# Runs and replies on shared models today. Takes the username twice.
_COUNT_SHARED_TODAY = (
    "SELECT (SELECT count(*) FROM runs WHERE created_by = %s AND shared_model "
    "AND created_at >= date_trunc('day', now(), 'UTC')) + "
    "(SELECT count(*) FROM run_messages m JOIN runs r ON r.id = m.run_id WHERE m.created_by = %s AND r.shared_model "
    "AND m.created_at >= date_trunc('day', now(), 'UTC')) AS n"
)
REPLYABLE_STATUSES = ("completed", "rejected")


class ReplyConflict(Exception):
    """The run is still working or waiting for a review, so it cannot take a reply yet."""


# Everything about an attachment except its bytes.
_ATTACHMENT_META = ("id, run_id, message_id, media_type, filename, width, height, byte_size, sha256, position, "
                    "created_at")
NewAttachment = tuple[NormalizedImage, str]  # (normalized image, sanitized file name)


def attachment_view(row: dict[str, Any]) -> dict[str, Any]:
    """The public metadata of an attachment (JSON-ready, no bytes)."""
    return {
        "id": str(row["id"]),
        "reply_id": row["message_id"],
        "media_type": row["media_type"],
        "filename": row["filename"],
        "width": row["width"],
        "height": row["height"],
        "byte_size": row["byte_size"],
        "sha256": row["sha256"],
    }


def image_ref(row: dict[str, Any]) -> dict[str, Any]:
    """What graph state keeps of an attachment: a reference the worker resolves per LLM call."""
    return {"id": str(row["id"]), "media_type": row["media_type"], "width": row["width"], "height": row["height"],
            "filename": row["filename"]}


def _insert_attachments(conn: Any, run_id: str, message_id: int | None, owner: str,
                        attachments: Sequence[NewAttachment]) -> list[dict[str, Any]]:
    rows = []
    for position, (image, filename) in enumerate(attachments):
        rows.append(conn.execute(
            f"""
            INSERT INTO attachments (id, run_id, message_id, owner, media_type, filename, width, height, byte_size,
                                     sha256, data, position)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING {_ATTACHMENT_META}
            """,
            (str(uuid.uuid4()), run_id, message_id, owner, image.media_type, filename, image.width, image.height,
             image.byte_size, image.sha256, image.data, position),
        ).fetchone())
    return rows


class Repository:
    def __init__(self, pool: ConnectionPool) -> None:
        self.pool = pool

    # Runs -----------------------------------------------------------------------------------------------
    def create_run(
        self,
        *,
        task: str,
        provider: str,
        model: str,
        max_steps: int,
        created_by: str,
        idempotency_key: str | None,
        connection_id: str | None = None,
        shared_model: bool = False,
        daily_limit: int | None = None,
        reasoning_effort: str | None = None,
        agent_profile: dict[str, Any] | None = None,
        attachments: Sequence[NewAttachment] = (),
    ) -> tuple[dict[str, Any], bool]:
        """Insert a run. Returns (run, created). A repeated Idempotency-Key returns the original run.

        With ``shared_model`` and a ``daily_limit``, the user's runs on shared models today are counted under a
        per-user transaction lock, so concurrent requests cannot both pass the limit. Raises ``QuotaExceeded``.
        ``attachments`` are stored in the same transaction as the run, so a run never exists without its images.
        """
        run_id = str(uuid.uuid4())
        with self.pool.connection() as conn, conn.transaction():
            if idempotency_key is not None:
                existing = conn.execute(
                    "SELECT * FROM runs WHERE idempotency_key = %s", (idempotency_key,)
                ).fetchone()
                if existing is not None:
                    return existing, False
            if shared_model and daily_limit is not None:
                conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                             (f"athena-quota:{created_by}",))
                if idempotency_key is not None:  # a concurrent repeat may have inserted while we waited
                    existing = conn.execute(
                        "SELECT * FROM runs WHERE idempotency_key = %s", (idempotency_key,)
                    ).fetchone()
                    if existing is not None:
                        return existing, False
                used = int(conn.execute(_COUNT_SHARED_TODAY, (created_by, created_by)).fetchone()["n"])
                if used >= daily_limit:
                    raise QuotaExceeded(daily_limit, used)
            row = conn.execute(
                """
                INSERT INTO runs (id, task, provider, model, status, created_by, idempotency_key, max_steps,
                                  connection_id, shared_model, reasoning_effort, agent_profile)
                VALUES (%s, %s, %s, %s, 'queued', %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (idempotency_key) DO NOTHING
                RETURNING *
                """,
                (run_id, task, provider, model, created_by, idempotency_key, max_steps, connection_id,
                 shared_model, reasoning_effort, Jsonb(agent_profile) if agent_profile is not None else None),
            ).fetchone()
            if row is not None:
                _insert_attachments(conn, run_id, None, created_by, attachments)
                return row, True
            existing = conn.execute("SELECT * FROM runs WHERE idempotency_key = %s", (idempotency_key,)).fetchone()
            assert existing is not None
            return existing, False

    def add_reply(self, *, run_id: str, created_by: str, message: str, daily_limit: int | None,
                  attachments: Sequence[NewAttachment] = ()) -> dict[str, Any]:
        """Record the requester's reply to a finished run and queue the run again, in one transaction.

        A reply on a shared model counts against the daily limit like a new run. Raises ``ReplyConflict`` while the
        run is not finished (so two replies cannot race) and ``QuotaExceeded``. ``attachments`` are stored with the
        reply in the same transaction.
        """
        with self.pool.connection() as conn, conn.transaction():
            run = conn.execute("SELECT * FROM runs WHERE id = %s FOR UPDATE", (run_id,)).fetchone()
            if run is None:
                raise KeyError(run_id)
            if run["status"] not in REPLYABLE_STATUSES:
                raise ReplyConflict(f"run {run_id} is {run['status']}")
            if run["shared_model"] and daily_limit is not None:
                conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                             (f"athena-quota:{created_by}",))
                used = int(conn.execute(_COUNT_SHARED_TODAY, (created_by, created_by)).fetchone()["n"])
                if used >= daily_limit:
                    raise QuotaExceeded(daily_limit, used)
            reply = conn.execute(
                "INSERT INTO run_messages (run_id, created_by, message) VALUES (%s, %s, %s) RETURNING *",
                (run_id, created_by, message),
            ).fetchone()
            stored = _insert_attachments(conn, run_id, reply["id"], created_by, attachments)
            conn.execute("UPDATE runs SET status = 'queued', error = NULL, updated_at = now() WHERE id = %s",
                         (run_id,))
            data: dict[str, Any] = {"reply_id": reply["id"], "message": message}
            if stored:
                data["attachments"] = [attachment_view(row) for row in stored]
            self._audit(conn, run_id, f"user:{created_by}", "follow_up_added", data)
            return reply

    # Attachments ----------------------------------------------------------------------------------------
    def list_attachments(self, run_id: str) -> list[dict[str, Any]]:
        """Metadata (no bytes) of the run's attachments: the task's first, then each reply's, in order."""
        with self.pool.connection() as conn:
            return conn.execute(
                f"SELECT {_ATTACHMENT_META} FROM attachments WHERE run_id = %s "
                "ORDER BY message_id NULLS FIRST, position",
                (run_id,),
            ).fetchall()

    def message_attachments(self, run_id: str, message_id: int | None) -> list[dict[str, Any]]:
        """Metadata of the images attached to the task (``message_id`` None) or to one reply."""
        with self.pool.connection() as conn:
            return conn.execute(
                f"SELECT {_ATTACHMENT_META} FROM attachments WHERE run_id = %s "
                "AND message_id IS NOT DISTINCT FROM %s ORDER BY position",
                (run_id, message_id),
            ).fetchall()

    def get_attachment(self, run_id: str, attachment_id: str) -> dict[str, Any] | None:
        """One attachment with its bytes, only when it belongs to ``run_id`` (the caller checks the run)."""
        with self.pool.connection() as conn:
            return conn.execute(
                f"SELECT {_ATTACHMENT_META}, data FROM attachments WHERE run_id = %s AND id = %s",
                (run_id, attachment_id),
            ).fetchone()

    def attachment_data(self, run_id: str, attachment_ids: Sequence[str]) -> dict[str, tuple[str, bytes]]:
        """{id: (media type, bytes)} for the run's attachments among ``attachment_ids`` (the worker's loader)."""
        if not attachment_ids:
            return {}
        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT id::text AS id, media_type, data FROM attachments WHERE run_id = %s AND id = ANY(%s::uuid[])",
                (run_id, list(attachment_ids)),
            ).fetchall()
        return {row["id"]: (row["media_type"], bytes(row["data"])) for row in rows}

    def pending_reply(self, run_id: str) -> dict[str, Any] | None:
        with self.pool.connection() as conn:
            return conn.execute(
                "SELECT * FROM run_messages WHERE run_id = %s AND applied_at IS NULL ORDER BY id DESC LIMIT 1",
                (run_id,),
            ).fetchone()

    def mark_reply_applied(self, reply_id: int) -> None:
        with self.pool.connection() as conn:
            conn.execute("UPDATE run_messages SET applied_at = coalesce(applied_at, now()) WHERE id = %s", (reply_id,))

    def count_shared_runs_today(self, username: str) -> int:
        with self.pool.connection() as conn:
            return int(conn.execute(_COUNT_SHARED_TODAY, (username, username)).fetchone()["n"])

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self.pool.connection() as conn:
            return conn.execute("SELECT * FROM runs WHERE id = %s", (run_id,)).fetchone()

    def list_runs(
        self, statuses: list[str] | None = None, limit: int = 100, created_by: str | None = None
    ) -> list[dict[str, Any]]:
        """Newest first. ``created_by`` limits the list to one user's runs."""
        clauses, params = [], []
        if statuses:
            clauses.append("status = ANY(%s)")
            params.append(statuses)
        if created_by is not None:
            clauses.append("created_by = %s")
            params.append(created_by)
        where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
        with self.pool.connection() as conn:
            return conn.execute(
                f"SELECT * FROM runs {where}ORDER BY created_at DESC LIMIT %s", (*params, limit)
            ).fetchall()

    def update_run(self, run_id: str, **fields: Any) -> None:
        allowed = {"status", "pending_escalation", "final_answer", "error", "step_count"}
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"unknown run fields: {sorted(unknown)}")
        assignments = ", ".join(f"{name} = %({name})s" for name in fields)
        params = {name: Jsonb(value) if name == "pending_escalation" and value is not None else value
                  for name, value in fields.items()}
        params["id"] = run_id
        with self.pool.connection() as conn:
            conn.execute(f"UPDATE runs SET {assignments}, updated_at = now() WHERE id = %(id)s", params)

    # Decisions ------------------------------------------------------------------------------------------
    def record_decision(
        self, *, run_id: str, escalation_id: str, decision: str, reviewer: str, comment: str
    ) -> dict[str, Any]:
        """Store a reviewer decision once, only for the escalation that is currently pending."""
        with self.pool.connection() as conn, conn.transaction():
            run = conn.execute("SELECT * FROM runs WHERE id = %s FOR UPDATE", (run_id,)).fetchone()
            if run is None:
                raise KeyError(run_id)
            pending = run["pending_escalation"] or {}
            if run["status"] != "awaiting_approval" or pending.get("id") != escalation_id:
                raise DecisionConflict(
                    f"run {run_id} is {run['status']} and its pending escalation is {pending.get('id')!r}"
                )
            inserted = conn.execute(
                """
                INSERT INTO escalation_decisions (escalation_id, run_id, kind, decision, reviewer, comment)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (escalation_id) DO NOTHING
                RETURNING *
                """,
                (escalation_id, run_id, pending.get("kind", "unknown"), decision, reviewer, comment),
            ).fetchone()
            if inserted is None:
                raise DecisionConflict(f"escalation {escalation_id} was already decided")
            conn.execute("UPDATE runs SET status = 'queued', updated_at = now() WHERE id = %s", (run_id,))
            self._audit(conn, run_id, f"reviewer:{reviewer}", "approval_decided",
                        {"escalation_id": escalation_id, "decision": decision, "comment": comment,
                         "kind": pending.get("kind")})
            return inserted

    def get_decision(self, escalation_id: str) -> dict[str, Any] | None:
        with self.pool.connection() as conn:
            return conn.execute(
                "SELECT * FROM escalation_decisions WHERE escalation_id = %s", (escalation_id,)
            ).fetchone()

    def mark_decision_applied(self, escalation_id: str) -> None:
        with self.pool.connection() as conn:
            conn.execute(
                "UPDATE escalation_decisions SET applied_at = coalesce(applied_at, now()) WHERE escalation_id = %s",
                (escalation_id,),
            )

    def list_decisions(self, run_id: str) -> list[dict[str, Any]]:
        with self.pool.connection() as conn:
            return conn.execute(
                "SELECT * FROM escalation_decisions WHERE run_id = %s ORDER BY decided_at", (run_id,)
            ).fetchall()

    # Celery task idempotency ----------------------------------------------------------------------------
    def task_is_done(self, key: str) -> bool:
        with self.pool.connection() as conn:
            row = conn.execute("SELECT status FROM task_executions WHERE idempotency_key = %s", (key,)).fetchone()
            return row is not None and row["status"] == "done"

    def task_started(self, key: str, run_id: str, task_name: str) -> int:
        with self.pool.connection() as conn:
            row = conn.execute(
                """
                INSERT INTO task_executions (idempotency_key, run_id, task_name, status)
                VALUES (%s, %s, %s, 'started')
                ON CONFLICT (idempotency_key) DO UPDATE
                    SET attempts = task_executions.attempts + 1, started_at = now()
                RETURNING attempts
                """,
                (key, run_id, task_name),
            ).fetchone()
            return int(row["attempts"])

    def task_done(self, key: str, outcome: str) -> None:
        with self.pool.connection() as conn:
            conn.execute(
                "UPDATE task_executions SET status = 'done', outcome = %s, finished_at = now() "
                "WHERE idempotency_key = %s",
                (outcome, key),
            )

    # Audit log --------------------------------------------------------------------------------------------
    @staticmethod
    def _audit(conn: Any, run_id: str | None, actor: str, event: str, data: dict[str, Any]) -> None:
        conn.execute(
            "INSERT INTO audit_log (run_id, actor, event, data, trace_id) VALUES (%s, %s, %s, %s, %s)",
            (run_id, actor, event, Jsonb(data), current_trace_id()),
        )

    def audit(self, run_id: str | None, actor: str, event: str, data: dict[str, Any] | None = None) -> None:
        with self.pool.connection() as conn:
            self._audit(conn, run_id, actor, event, data or {})

    def list_audit(self, run_id: str, limit: int = 200) -> list[dict[str, Any]]:
        with self.pool.connection() as conn:
            return conn.execute(
                "SELECT id, ts, actor, event, data, trace_id FROM audit_log WHERE run_id = %s ORDER BY id LIMIT %s",
                (run_id, limit),
            ).fetchall()

    def list_tool_executions(self, run_id: str) -> list[dict[str, Any]]:
        with self.pool.connection() as conn:
            return conn.execute(
                "SELECT tool_call_id, tool_name, arguments, status, result, executions, replays, created_at, "
                "completed_at FROM tool_executions WHERE run_id = %s ORDER BY created_at",
                (run_id,),
            ).fetchall()

    # API tokens -------------------------------------------------------------------------------------------
    @staticmethod
    def hash_token(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def create_token(self, username: str, role: str) -> str:
        token = secrets.token_urlsafe(32)
        with self.pool.connection() as conn:
            conn.execute(
                "INSERT INTO api_tokens (token_hash, username, role) VALUES (%s, %s, %s)",
                (self.hash_token(token), username, role),
            )
        return token

    def resolve_token(self, token: str) -> dict[str, Any] | None:
        with self.pool.connection() as conn:
            return conn.execute(
                "SELECT username, role FROM api_tokens WHERE token_hash = %s AND revoked_at IS NULL",
                (self.hash_token(token),),
            ).fetchone()

    def revoke_token(self, token: str) -> bool:
        """Revoke a CLI token. True when a live token was revoked."""
        with self.pool.connection() as conn:
            return conn.execute(
                "UPDATE api_tokens SET revoked_at = now() WHERE token_hash = %s AND revoked_at IS NULL",
                (self.hash_token(token),),
            ).rowcount > 0

    # Console sessions (guests and Google users) -------------------------------------------------------------
    def create_session(
        self, *, kind: str, username: str, email: str | None, email_verified: bool, display_name: str,
        ttl_hours: float,
    ) -> tuple[str, datetime]:
        """Issue a session token (returned once; only its hash is stored). Returns (token, expires_at)."""
        token = secrets.token_urlsafe(32)
        with self.pool.connection() as conn:
            row = conn.execute(
                """
                INSERT INTO user_sessions (token_hash, username, kind, email, email_verified, display_name,
                                           expires_at)
                VALUES (%s, %s, %s, %s, %s, %s, now() + make_interval(secs => %s))
                RETURNING expires_at
                """,
                (self.hash_token(token), username, kind, email, email_verified, display_name, ttl_hours * 3600),
            ).fetchone()
        return token, row["expires_at"]

    def resolve_session(self, token: str) -> dict[str, Any] | None:
        with self.pool.connection() as conn:
            return conn.execute(
                "SELECT username, kind, email, email_verified, display_name, expires_at FROM user_sessions "
                "WHERE token_hash = %s AND revoked_at IS NULL AND expires_at > now()",
                (self.hash_token(token),),
            ).fetchone()

    def revoke_session(self, token: str) -> None:
        with self.pool.connection() as conn:
            conn.execute(
                "UPDATE user_sessions SET revoked_at = now() WHERE token_hash = %s AND revoked_at IS NULL",
                (self.hash_token(token),),
            )

    # Console preferences ---------------------------------------------------------------------------------
    def get_preferences(self, username: str) -> dict[str, Any] | None:
        with self.pool.connection() as conn:
            row = conn.execute(
                "SELECT preferences FROM user_preferences WHERE username = %s", (username,)
            ).fetchone()
            return row["preferences"] if row else None

    def save_preferences(self, username: str, preferences: dict[str, Any]) -> None:
        with self.pool.connection() as conn:
            conn.execute(
                """
                INSERT INTO user_preferences (username, preferences) VALUES (%s, %s)
                ON CONFLICT (username) DO UPDATE SET preferences = EXCLUDED.preferences, updated_at = now()
                """,
                (username, Jsonb(preferences)),
            )
