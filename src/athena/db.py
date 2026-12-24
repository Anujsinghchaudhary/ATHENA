"""PostgreSQL connections, schema migration and per-run advisory locks."""

from __future__ import annotations

import contextlib
import logging
import uuid
from collections.abc import Iterator
from typing import Any

import psycopg
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from athena.config import Settings

log = logging.getLogger(__name__)

# PostgresSaver requires autocommit, prepare_threshold=0 and dict rows; ATHENA's own queries use explicit
# transactions (conn.transaction()) on the same kind of connection.
CONNECTION_KWARGS: dict[str, Any] = {"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row}
_MIGRATION_LOCK = 0x415448454E41  # "ATHENA"

SCHEMA: list[str] = [
    """
    CREATE TABLE IF NOT EXISTS runs (
        id uuid PRIMARY KEY,
        task text NOT NULL,
        provider text NOT NULL CHECK (provider IN ('openai', 'anthropic')),
        model text NOT NULL,
        status text NOT NULL CHECK (status IN ('queued', 'running', 'awaiting_approval', 'completed',
                                               'rejected', 'failed')),
        created_by text NOT NULL,
        idempotency_key text UNIQUE,
        max_steps integer NOT NULL,
        step_count integer NOT NULL DEFAULT 0,
        pending_escalation jsonb,
        final_answer text,
        error text,
        created_at timestamptz NOT NULL DEFAULT now(),
        updated_at timestamptz NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS runs_status_idx ON runs (status, updated_at DESC)",
    """
    CREATE TABLE IF NOT EXISTS escalation_decisions (
        escalation_id text PRIMARY KEY,
        run_id uuid NOT NULL REFERENCES runs (id),
        kind text NOT NULL,
        decision text NOT NULL CHECK (decision IN ('approve', 'reject')),
        reviewer text NOT NULL,
        comment text NOT NULL DEFAULT '',
        decided_at timestamptz NOT NULL DEFAULT now(),
        applied_at timestamptz
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS tool_executions (
        idempotency_key text PRIMARY KEY,
        run_id uuid NOT NULL REFERENCES runs (id),
        tool_call_id text NOT NULL,
        tool_name text NOT NULL,
        arguments jsonb NOT NULL,
        status text NOT NULL CHECK (status IN ('started', 'succeeded')),
        result jsonb,
        executions integer NOT NULL DEFAULT 0,
        replays integer NOT NULL DEFAULT 0,
        created_at timestamptz NOT NULL DEFAULT now(),
        completed_at timestamptz
    )
    """,
    "CREATE INDEX IF NOT EXISTS tool_executions_run_idx ON tool_executions (run_id)",
    """
    CREATE TABLE IF NOT EXISTS task_executions (
        idempotency_key text PRIMARY KEY,
        run_id uuid NOT NULL REFERENCES runs (id),
        task_name text NOT NULL,
        status text NOT NULL CHECK (status IN ('started', 'done')),
        attempts integer NOT NULL DEFAULT 1,
        outcome text,
        started_at timestamptz NOT NULL DEFAULT now(),
        finished_at timestamptz
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS audit_log (
        id bigserial PRIMARY KEY,
        run_id uuid REFERENCES runs (id),
        ts timestamptz NOT NULL DEFAULT now(),
        actor text NOT NULL,
        event text NOT NULL,
        data jsonb NOT NULL DEFAULT '{}'::jsonb,
        trace_id text
    )
    """,
    "CREATE INDEX IF NOT EXISTS audit_log_run_idx ON audit_log (run_id, id)",
    """
    CREATE TABLE IF NOT EXISTS tickets (
        id bigserial PRIMARY KEY,
        run_id uuid NOT NULL REFERENCES runs (id),
        idempotency_key text NOT NULL UNIQUE,
        title text NOT NULL,
        description text NOT NULL,
        severity text NOT NULL,
        service text NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS notifications (
        id bigserial PRIMARY KEY,
        run_id uuid NOT NULL REFERENCES runs (id),
        idempotency_key text NOT NULL UNIQUE,
        channel text NOT NULL,
        message text NOT NULL,
        status text NOT NULL DEFAULT 'queued',
        created_at timestamptz NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS api_tokens (
        token_hash text PRIMARY KEY,
        username text NOT NULL,
        role text NOT NULL CHECK (role IN ('requester', 'reviewer')),
        created_at timestamptz NOT NULL DEFAULT now(),
        revoked_at timestamptz
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS user_preferences (
        username text PRIMARY KEY,
        preferences jsonb NOT NULL,
        updated_at timestamptz NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS provider_connections (
        id uuid PRIMARY KEY,
        preset text NOT NULL,
        name text NOT NULL,
        base_url text NOT NULL,
        api_key_encrypted text,
        api_key_hint text NOT NULL DEFAULT '',
        status text NOT NULL CHECK (status IN ('connected', 'failed')),
        status_detail text NOT NULL DEFAULT '',
        models jsonb NOT NULL DEFAULT '[]'::jsonb,
        created_by text NOT NULL,
        verified_at timestamptz,
        created_at timestamptz NOT NULL DEFAULT now(),
        updated_at timestamptz NOT NULL DEFAULT now()
    )
    """,
    # Runs can use a connection: provider is then the connection's preset (groq, ollama, ...).
    "ALTER TABLE runs ADD COLUMN IF NOT EXISTS connection_id uuid REFERENCES provider_connections (id)",
    "ALTER TABLE runs DROP CONSTRAINT IF EXISTS runs_provider_check",
    "ALTER TABLE runs ADD CONSTRAINT runs_provider_check CHECK (provider ~ '^[a-z][a-z0-9_]{1,40}$')",
    # Console sessions: guests (no sign-in) and Google users. Only the SHA-256 of the session token is stored.
    """
    CREATE TABLE IF NOT EXISTS user_sessions (
        token_hash text PRIMARY KEY,
        username text NOT NULL,
        kind text NOT NULL CHECK (kind IN ('guest', 'google')),
        email text,
        email_verified boolean NOT NULL DEFAULT false,
        display_name text NOT NULL DEFAULT '',
        created_at timestamptz NOT NULL DEFAULT now(),
        expires_at timestamptz NOT NULL,
        revoked_at timestamptz
    )
    """,
    "CREATE INDEX IF NOT EXISTS user_sessions_username_idx ON user_sessions (username)",
    "CREATE INDEX IF NOT EXISTS user_sessions_kind_expiry_idx ON user_sessions (kind, expires_at)",
    # Runs on shared models (server providers, shared connections) count against the daily limits.
    "ALTER TABLE runs ADD COLUMN IF NOT EXISTS shared_model boolean NOT NULL DEFAULT false",
    "CREATE INDEX IF NOT EXISTS runs_created_by_idx ON runs (created_by, created_at DESC)",
    # A connection's owner may use it alone; NULL means an admin shared it with everyone. Connections saved before
    # owners existed become private to whoever added them (done together with adding the column, so only once):
    # sharing with anonymous visitors is an admin's explicit choice, never a side effect of an upgrade.
    """
    DO $$
    BEGIN
        IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                       WHERE table_schema = current_schema() AND table_name = 'provider_connections'
                         AND column_name = 'owner') THEN
            ALTER TABLE provider_connections ADD COLUMN owner text;
            UPDATE provider_connections SET owner = created_by;
        END IF;
    END
    $$
    """,
    # The model list shows connections by name, so one person's two connections need different names.
    "DROP INDEX IF EXISTS provider_connections_name_key",
    ("CREATE UNIQUE INDEX IF NOT EXISTS provider_connections_owner_name_key "
     "ON provider_connections (coalesce(owner, ''), lower(name))"),
    # Replies to a finished run: the run continues as one conversation (athena.runner applies them).
    """
    CREATE TABLE IF NOT EXISTS run_messages (
        id bigserial PRIMARY KEY,
        run_id uuid NOT NULL REFERENCES runs (id),
        created_by text NOT NULL,
        message text NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now(),
        applied_at timestamptz
    )
    """,
    "CREATE INDEX IF NOT EXISTS run_messages_run_idx ON run_messages (run_id, id)",
    "CREATE INDEX IF NOT EXISTS run_messages_created_by_idx ON run_messages (created_by, created_at)",
    # The reasoning effort a run asked for (athena.providers.capabilities.EFFORTS); NULL uses the server setting.
    "ALTER TABLE runs ADD COLUMN IF NOT EXISTS reasoning_effort text",
    "ALTER TABLE runs DROP CONSTRAINT IF EXISTS runs_reasoning_effort_check",
    ("ALTER TABLE runs ADD CONSTRAINT runs_reasoning_effort_check CHECK (reasoning_effort IS NULL OR "
     "reasoning_effort IN ('none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'))"),
    # Skills and custom agents saved per user (athena.library). A skill is only its SKILL.md text; nothing runs.
    """
    CREATE TABLE IF NOT EXISTS skills (
        id uuid PRIMARY KEY,
        owner text NOT NULL,
        name text NOT NULL,
        description text NOT NULL,
        instructions text NOT NULL,
        source text NOT NULL CHECK (source IN ('upload', 'github')),
        source_url text,
        created_at timestamptz NOT NULL DEFAULT now(),
        updated_at timestamptz NOT NULL DEFAULT now()
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS skills_owner_name_key ON skills (owner, lower(name))",
    """
    CREATE TABLE IF NOT EXISTS custom_agents (
        id uuid PRIMARY KEY,
        owner text NOT NULL,
        name text NOT NULL,
        description text NOT NULL DEFAULT '',
        role text NOT NULL DEFAULT '',
        rules text NOT NULL DEFAULT '',
        style text NOT NULL DEFAULT '',
        instructions text NOT NULL,
        skill_ids jsonb NOT NULL DEFAULT '[]'::jsonb,
        created_at timestamptz NOT NULL DEFAULT now(),
        updated_at timestamptz NOT NULL DEFAULT now()
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS custom_agents_owner_name_key ON custom_agents (owner, lower(name))",
    # The run's snapshot of the chosen agent and skills (athena.agents.build_profile), so later edits never change it.
    "ALTER TABLE runs ADD COLUMN IF NOT EXISTS agent_profile jsonb",
    # Images attached to a run's task (message_id NULL) or to a reply (athena.images normalized them). Deleting the
    # run or the reply deletes its images. Graph state and checkpoints hold only the ids.
    """
    CREATE TABLE IF NOT EXISTS attachments (
        id uuid PRIMARY KEY,
        run_id uuid NOT NULL REFERENCES runs (id) ON DELETE CASCADE,
        message_id bigint REFERENCES run_messages (id) ON DELETE CASCADE,
        owner text NOT NULL,
        media_type text NOT NULL CHECK (media_type IN ('image/png', 'image/jpeg')),
        filename text NOT NULL DEFAULT '',
        width integer NOT NULL CHECK (width > 0),
        height integer NOT NULL CHECK (height > 0),
        byte_size integer NOT NULL CHECK (byte_size > 0),
        sha256 text NOT NULL,
        data bytea NOT NULL,
        position smallint NOT NULL DEFAULT 0,
        created_at timestamptz NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS attachments_run_idx ON attachments (run_id, created_at, position)",
    "CREATE INDEX IF NOT EXISTS attachments_message_idx ON attachments (message_id)",
]


def conninfo(settings: Settings) -> str:
    return settings.database_url.get_secret_value()


def connect(settings: Settings) -> psycopg.Connection[dict[str, Any]]:
    return psycopg.connect(conninfo(settings), **CONNECTION_KWARGS)


def create_pool(settings: Settings, *, min_size: int = 1, max_size: int = 8, name: str = "athena") -> ConnectionPool:
    return ConnectionPool(
        conninfo(settings),
        min_size=min_size,
        max_size=max_size,
        kwargs=CONNECTION_KWARGS,
        name=name,
        timeout=30,
        open=True,
    )


def migrate(settings: Settings) -> None:
    """Create ATHENA's tables and LangGraph's checkpoint tables. Safe to run concurrently and repeatedly."""
    with connect(settings) as conn:
        conn.execute("SELECT pg_advisory_lock(%s)", (_MIGRATION_LOCK,))
        try:
            for statement in SCHEMA:
                conn.execute(statement)
            PostgresSaver(conn).setup()
        finally:
            conn.execute("SELECT pg_advisory_unlock(%s)", (_MIGRATION_LOCK,))
    log.info("database schema is up to date")


def run_lock_key(run_id: str) -> int:
    return int.from_bytes(uuid.UUID(run_id).bytes[:8], "big", signed=True)


@contextlib.contextmanager
def run_lock(settings: Settings, run_id: str) -> Iterator[bool]:
    """Session-level advisory lock held for as long as a worker executes the run.

    Yields False when another live session holds it. If the holder dies, PostgreSQL ends its session and
    releases the lock, so a crashed worker never blocks recovery.
    """
    with connect(settings) as conn:
        acquired = bool(conn.execute("SELECT pg_try_advisory_lock(%s) AS ok", (run_lock_key(run_id),)).fetchone()["ok"])
        try:
            yield acquired
        finally:
            if acquired:
                conn.execute("SELECT pg_advisory_unlock(%s)", (run_lock_key(run_id),))


def is_run_locked(conn: psycopg.Connection[Any], run_id: str) -> bool:
    """True when some session holds the run's advisory lock (probe without keeping it)."""
    key = run_lock_key(run_id)
    got = bool(conn.execute("SELECT pg_try_advisory_lock(%s) AS ok", (key,)).fetchone()["ok"])
    if got:
        conn.execute("SELECT pg_advisory_unlock(%s)", (key,))
    return not got
