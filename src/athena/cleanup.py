"""Delete the data of guests who are gone.

A guest's history is reachable only from the browser tab that started it, so once the guest's last session ended
(expired or signed out) more than ``ATHENA_GUEST_RETENTION_HOURS`` ago, nobody but an admin can see it. The purge
then deletes everything the guest owns: runs and everything recorded about them (LangGraph checkpoints, audit
events, decisions, tool and task ledgers, tickets, notifications), the guest's private connections (encrypted
keys included), skills, custom agents, preferences, sessions and run summaries in long-term memory. Guests with a
queued or running run are skipped until it ends. Ended Google sessions are deleted too; Google users' data stays.

Runs hourly in the worker (Celery beat) and on demand: ``python -m athena.cli purge-guests``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from langgraph.checkpoint.postgres import PostgresSaver
from psycopg_pool import ConnectionPool

from athena.config import Settings
from athena.tools.base import TransientToolError

log = logging.getLogger(__name__)

ACTIVE_STATUSES = ("queued", "running")
# Child tables keyed by run_id, deleted before the runs themselves (foreign keys).
_RUN_TABLES = ("escalation_decisions", "tool_executions", "task_executions", "tickets", "notifications",
               "run_messages")

# A session ended at revoked_at when it was revoked, else at expires_at (least() ignores NULLs).
_GONE_GUESTS = """
    SELECT s.username FROM user_sessions s
    WHERE s.kind = 'guest'
    GROUP BY s.username
    HAVING max(least(s.expires_at, s.revoked_at)) < %(cutoff)s
       AND NOT EXISTS (SELECT 1 FROM runs r WHERE r.created_by = s.username AND r.status = ANY(%(active)s))
    ORDER BY s.username
    LIMIT %(batch)s
"""


class MemoryEraser(Protocol):
    def forget_runs(self, run_ids: list[str]) -> None: ...


@dataclass(frozen=True)
class PurgeResult:
    guests: int
    runs: int


def retention_cutoff(now: datetime, hours: float) -> datetime:
    """Sessions that ended before this moment are past the retention period."""
    return now.astimezone(UTC) - timedelta(hours=hours)


def _delete_guests(conn: Any, usernames: list[str]) -> tuple[list[str], list[str]]:
    """Delete the guests' rows in one transaction. Returns (deleted guests, deleted run ids).

    The runs are locked first; a guest whose run became active since the selection is left for the next purge.
    """
    rows = conn.execute(
        "SELECT id::text AS id, created_by, status FROM runs WHERE created_by = ANY(%s) FOR UPDATE", (usernames,)
    ).fetchall()
    busy = {row["created_by"] for row in rows if row["status"] in ACTIVE_STATUSES}
    guests = [name for name in usernames if name not in busy]
    run_ids = [row["id"] for row in rows if row["created_by"] not in busy]
    actors = [f"user:{name}" for name in guests]
    conn.execute("DELETE FROM audit_log WHERE run_id = ANY(%s::uuid[]) OR actor = ANY(%s)", (run_ids, actors))
    for table in _RUN_TABLES:
        conn.execute(f"DELETE FROM {table} WHERE run_id = ANY(%s::uuid[])", (run_ids,))
    conn.execute("DELETE FROM runs WHERE id = ANY(%s::uuid[])", (run_ids,))
    # Nobody else can run on a guest's private connection, but never leave a dangling reference.
    conn.execute(
        "UPDATE runs SET connection_id = NULL WHERE connection_id IN "
        "(SELECT id FROM provider_connections WHERE owner = ANY(%s))", (guests,)
    )
    conn.execute("DELETE FROM provider_connections WHERE owner = ANY(%s)", (guests,))
    conn.execute("DELETE FROM skills WHERE owner = ANY(%s)", (guests,))
    conn.execute("DELETE FROM custom_agents WHERE owner = ANY(%s)", (guests,))
    conn.execute("DELETE FROM user_preferences WHERE username = ANY(%s)", (guests,))
    conn.execute("DELETE FROM user_sessions WHERE username = ANY(%s)", (guests,))
    return guests, run_ids


def _forget(saver: PostgresSaver, memory: MemoryEraser, run_ids: list[str]) -> None:
    """Checkpoints and memory live outside the transaction; a failure here leaves only unreachable data."""
    for run_id in run_ids:
        try:
            saver.delete_thread(run_id)
        except Exception:  # noqa: BLE001 - keep purging; the run row is already gone
            log.exception("could not delete the checkpoints of a purged run")
    try:
        memory.forget_runs(run_ids)
    except TransientToolError as exc:
        log.warning("could not delete purged runs from memory: %s", exc)


def purge_guests(settings: Settings, pool: ConnectionPool, memory: MemoryEraser, *, batch: int = 200,
                 now: datetime | None = None) -> PurgeResult:
    cutoff = retention_cutoff(now or datetime.now(UTC), settings.guest_retention_hours)
    saver = PostgresSaver(pool)
    total_guests = total_runs = 0
    while True:
        with pool.connection() as conn:
            usernames = [row["username"] for row in conn.execute(
                _GONE_GUESTS, {"cutoff": cutoff, "active": list(ACTIVE_STATUSES), "batch": batch}
            ).fetchall()]
            if not usernames:
                break
            with conn.transaction():
                guests, run_ids = _delete_guests(conn, usernames)
        _forget(saver, memory, run_ids)
        total_guests += len(guests)
        total_runs += len(run_ids)
        if len(usernames) < batch or not guests:
            break
    with pool.connection() as conn:
        sessions = conn.execute(
            "DELETE FROM user_sessions WHERE kind = 'google' AND least(expires_at, revoked_at) < %s", (cutoff,)
        ).rowcount
    log.info("guest cleanup: %d guests, %d runs, %d ended Google sessions removed", total_guests, total_runs,
             sessions)
    return PurgeResult(guests=total_guests, runs=total_runs)
